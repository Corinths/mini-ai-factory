"""Tenants and their API keys, stored in Redis.

A tenant is one customer of the gateway: a team, an app, a test harness. It
has a token budget (tokens per minute and a burst size, see budget.py) and one
or more API keys. Clients send a key as `Authorization: Bearer <key>`, the
header every OpenAI client library already sends, so pointing a client at the
gateway means changing its base URL and its API key, nothing else.

Keys are never stored, only their SHA-256 hashes
----------------------------------------------------
`create_key` makes a key, stores its hash and returns the key once; nothing
can show it again. On each request the presented key is hashed and the hash is
looked up. Someone who reads the Redis data (a backup, a misconfigured port)
gets hashes, which cannot be sent as keys.

Why a plain, fast hash is enough here, when passwords need a slow one such as
argon2 or bcrypt: slow hashes exist because passwords are guessable, so an
attacker with a stolen hash tries billions of likely passwords. These keys are
32 random bytes (256 bits) from the operating system's secure generator;
there is nothing likely to try, so no amount of hashing speed helps an
attacker. A fast hash also keeps the lookup cheap on every request. This is
the common practice for random, high-entropy API tokens.

Lookup by hash also avoids a timing leak: the gateway never compares a
presented key with a stored one character by character, so response time says
nothing about how much of a guess was right.

Redis layout (every key starts with `maf:`, the project prefix, so the data is
easy to find and cannot collide with anything else sharing the database):

    maf:tenants                SET   of tenant ids
    maf:tenant:{id}            HASH  tokens_per_minute, burst, created_at
    maf:tenant:{id}:keys       SET   of that tenant's key ids
    maf:apikey:{sha256 hex}    HASH  tenant_id, key_id, created_at
    maf:keyid:{key id}         STRING  the sha256 hex, so a key can be revoked
                                       by its id without knowing the key
    maf:bucket:{id}            HASH  the token bucket (budget.py)

Rationale: docs/adr/004-tenant-keys-and-token-budgets-in-redis.md.
"""

import hashlib
import re
import secrets
import time
from dataclasses import dataclass
from typing import Annotated

import redis.asyncio as redis
from fastapi import Depends, Request
from redis.exceptions import RedisError

from gateway.config import Settings, get_settings
from gateway.errors import GatewayError

# Every key starts with this prefix. It makes a leaked key recognisable: the
# project's gitleaks rule (.gitleaks.toml) looks for it, and so can anyone
# reading a log or a paste. It is the same idea as GitHub's `ghp_`.
KEY_PREFIX = "maf_"

# Tenant ids end up in Redis key names and as a label on every metric, so they
# are short, lower-case and free of anything that needs escaping.
TENANT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


@dataclass(frozen=True)
class Tenant:
    """A tenant as the request path needs it: who, and its budget."""

    id: str
    tokens_per_minute: int
    burst: int


@dataclass(frozen=True)
class IssuedKey:
    """What create_key returns. `key` is shown once and never stored."""

    key_id: str
    key: str


def hash_key(key: str) -> str:
    """SHA-256 of the key, as hex: what Redis stores and looks up."""
    return hashlib.sha256(key.encode()).hexdigest()


class TenantStore:
    """Reads and writes tenants and keys. Used by the gateway and gateway-admin.

    Only the admin CLI writes; the gateway only calls `authenticate`.
    """

    def __init__(self, client: redis.Redis) -> None:
        self._redis = client

    async def set_tenant(
        self, tenant_id: str, *, tokens_per_minute: int, burst: int | None = None
    ) -> Tenant:
        """Create a tenant, or change an existing tenant's budget.

        burst: the most tokens the tenant can spend at once, i.e. the bucket's
        size. Defaults to one minute's worth, so an idle tenant can send one
        large request (or a quick series of small ones) without waiting.
        """
        if not TENANT_ID_PATTERN.fullmatch(tenant_id):
            raise ValueError(
                "tenant id must be 1-63 characters: lower-case letters, digits, "
                "'_' and '-', starting with a letter or digit"
            )
        if tokens_per_minute <= 0:
            raise ValueError("tokens_per_minute must be positive")
        burst = tokens_per_minute if burst is None else burst
        if burst <= 0:
            raise ValueError("burst must be positive")

        # A pipeline with transaction=True sends the commands as one MULTI/EXEC
        # block: Redis applies all of them or none, and no request sees a
        # half-written tenant.
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.sadd("maf:tenants", tenant_id)
            pipe.hset(
                f"maf:tenant:{tenant_id}",
                mapping={"tokens_per_minute": tokens_per_minute, "burst": burst},
            )
            # Keep the original creation time when updating an existing tenant.
            pipe.hsetnx(f"maf:tenant:{tenant_id}", "created_at", int(time.time()))
            await pipe.execute()
        return Tenant(tenant_id, tokens_per_minute, burst)

    async def create_key(self, tenant_id: str) -> IssuedKey:
        """Issue a new API key for an existing tenant.

        The key id (`key_` plus 8 hex characters) is not secret: it names the
        key in listings and in `revoke-key`, so a key can be identified and
        revoked without anyone handling the key itself.
        """
        if not await self._redis.sismember("maf:tenants", tenant_id):
            raise ValueError(f"no tenant {tenant_id!r}; create it with set-tenant")
        # token_urlsafe(32): 32 random bytes from the OS's secure generator,
        # as 43 URL-safe base64 characters. Safe in a header with no escaping.
        key = KEY_PREFIX + secrets.token_urlsafe(32)
        key_id = "key_" + secrets.token_hex(4)
        digest = hash_key(key)
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hset(
                f"maf:apikey:{digest}",
                mapping={
                    "tenant_id": tenant_id,
                    "key_id": key_id,
                    "created_at": int(time.time()),
                },
            )
            pipe.set(f"maf:keyid:{key_id}", digest)
            pipe.sadd(f"maf:tenant:{tenant_id}:keys", key_id)
            await pipe.execute()
        return IssuedKey(key_id=key_id, key=key)

    async def revoke_key(self, key_id: str) -> bool:
        """Delete a key by its id. Takes effect on the next request.

        Returns False if there was no such key. There is no cache in front of
        Redis, so a revoked key stops working immediately on every replica.
        """
        digest = await self._redis.get(f"maf:keyid:{key_id}")
        if digest is None:
            return False
        tenant_id = await self._redis.hget(f"maf:apikey:{digest}", "tenant_id")
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.delete(f"maf:apikey:{digest}", f"maf:keyid:{key_id}")
            if tenant_id is not None:
                pipe.srem(f"maf:tenant:{tenant_id}:keys", key_id)
            await pipe.execute()
        return True

    async def list_tenants(self) -> list[tuple[Tenant, list[str]]]:
        """Every tenant with its key ids (never the keys), sorted by id."""
        result = []
        for tenant_id in sorted(await self._redis.smembers("maf:tenants")):
            tenant = await self._load_tenant(tenant_id)
            if tenant is not None:
                key_ids = await self._redis.smembers(f"maf:tenant:{tenant_id}:keys")
                result.append((tenant, sorted(key_ids)))
        return result

    async def authenticate(self, key: str) -> Tenant | None:
        """The tenant a presented key belongs to, or None if it is not valid.

        Two reads: key hash to tenant id, then the tenant's budget. The budget
        is read on every request rather than cached, so `set-tenant` changes
        apply immediately. Two small reads on a local Redis take well under a
        millisecond, next to a model call of seconds.
        """
        tenant_id = await self._redis.hget(f"maf:apikey:{hash_key(key)}", "tenant_id")
        if tenant_id is None:
            return None
        return await self._load_tenant(tenant_id)

    async def _load_tenant(self, tenant_id: str) -> Tenant | None:
        fields = await self._redis.hgetall(f"maf:tenant:{tenant_id}")
        if not fields:
            return None
        return Tenant(
            id=tenant_id,
            tokens_per_minute=int(fields["tokens_per_minute"]),
            burst=int(fields["burst"]),
        )


# --- Request-path dependency ------------------------------------------------


def get_redis(request: Request) -> redis.Redis | None:
    """The process's shared Redis client (opened in main.lifespan), if any.

    None when auth is disabled (no Redis is configured then). A dependency,
    like the upstream client, so tests can swap in an in-memory Redis
    (fakeredis) without changing the code under test.
    """
    return getattr(request.app.state, "redis", None)


def _unauthorized(message: str) -> GatewayError:
    # 401 with `WWW-Authenticate: Bearer`, which HTTP requires on a 401 and
    # which names the scheme the client should use. invalid_api_key is the
    # code OpenAI's API returns for the same situation.
    return GatewayError(
        401,
        message,
        "invalid_request_error",
        "invalid_api_key",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def current_tenant(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    client: Annotated[redis.Redis | None, Depends(get_redis)],
) -> Tenant | None:
    """FastAPI dependency: the calling tenant, or None when auth is disabled.

    Runs before the request body is validated, so a caller without a valid key
    learns nothing about the API, not even whether its body was well formed.

    The messages never contain the key that was sent: an error body ends up in
    client logs, and a key in a client log is a leaked key.
    """
    if settings.auth_mode == "disabled":
        return None

    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not key.strip():
        raise _unauthorized(
            "Missing API key. Send it as 'Authorization: Bearer <key>'."
        )
    key = key.strip()
    # Cheap rejection of anything that cannot be a key, without a Redis call.
    if not key.startswith(KEY_PREFIX) or len(key) > 128:
        raise _unauthorized("Invalid API key.")

    try:
        if client is None:
            # Settings make this impossible (api_key mode requires a Redis
            # URL), but if it ever happens, refuse rather than admit.
            raise RedisError("no Redis client configured")
        tenant = await TenantStore(client).authenticate(key)
    except RedisError as exc:
        # Fail closed: if keys cannot be checked, nobody gets in. Letting
        # requests through while Redis is down would turn an outage into an
        # open, unmetered gateway. The tradeoff (an availability hit) is
        # discussed in ADR-004.
        raise GatewayError(
            503,
            "The gateway cannot check API keys right now. Try again shortly.",
            "service_unavailable",
            "auth_unavailable",
        ) from exc
    if tenant is None:
        raise _unauthorized("Invalid API key.")
    return tenant
