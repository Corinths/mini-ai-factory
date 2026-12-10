"""Per-tenant token budgets: a token bucket in Redis.

The rule a tenant lives under
-----------------------------
Each tenant has a bucket that holds up to `burst` tokens and refills at
`tokens_per_minute / 60` tokens per second. A request takes its cost out of
the bucket; if the bucket does not hold enough, the request is turned away
with 429 and told how long until it would fit (`Retry-After`). So a tenant can
spend `burst` tokens at once after a quiet spell, and `tokens_per_minute`
sustained, which is how OpenAI and most model APIs express their limits.

Why tokens and not requests: one request can cost 20 tokens or 20,000, and the
model's time (the scarce resource) grows with tokens. A requests-per-minute
limit would let one tenant monopolise the model with a few huge requests.

Reserve first, settle later
---------------------------
The true cost of a request (prompt tokens plus answer tokens) is only known
once the model has answered, but the decision to admit it has to be made
before. So, as in the "reserve and reconcile" pattern used for metered APIs:

1. reserve(): before calling the model, take an estimate out of the bucket:
   the prompt's estimated tokens plus the most the answer can cost
   (`max_tokens`, or GATEWAY_BUDGET_DEFAULT_COMPLETION_TOKENS when the client
   did not set it). Not enough in the bucket: 429, and the model is never
   called.
2. settle(): after the call, put back (or take more of) the difference
   between the reservation and what the call really used. See tokens_used()
   for how "really used" is decided.

The bucket may go below zero at settle time: a client that set no max_tokens
and got a long answer used more than was reserved. The debt is real
(the model did that work), so the tenant waits it off before the next request
fits, rather than the gateway forgetting it.

Why the arithmetic runs inside Redis, as a Lua script
-----------------------------------------------------
Reading the bucket, deciding and writing it back must happen as one step. If
two gateway replicas (Phase 4) each read "1,000 tokens left" and each admit a
900-token request, the tenant has spent 1,800. Redis runs a Lua script
atomically: no other command touches the bucket while it runs. The script
also takes the time from Redis itself (the TIME command), so replicas whose
clocks disagree still agree on how much has refilled.

Rationale: docs/adr/004-tenant-keys-and-token-budgets-in-redis.md.
"""

import logging
import math
from dataclasses import dataclass

import redis.asyncio as redis
from redis.exceptions import RedisError

from gateway.errors import GatewayError
from gateway.schemas import ChatMessage
from gateway.telemetry import ChatCallTelemetry, record_budget_rejection
from gateway.tenants import Tenant

logger = logging.getLogger(__name__)

# Shared by both scripts: bring the bucket up to date. A bucket that does not
# exist yet (new tenant, or expired after being full for a while) is full.
# Floats are stored as strings with Lua's tostring, which keeps 14 significant
# digits; fractions of a token matter because refill is continuous.
_REFILL = """
local now_parts = redis.call('TIME')
local now = tonumber(now_parts[1]) + tonumber(now_parts[2]) / 1000000
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil or ts == nil then
  tokens = capacity
  ts = now
end
tokens = math.min(capacity, tokens + math.max(0, now - ts) * rate)
"""

# Write the bucket back, and let Redis delete it once it would be full again
# anyway: a full bucket and a missing one mean the same thing, so idle tenants
# cost no memory. (capacity - tokens) / rate is the time to refill to full.
_SAVE = """
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('EXPIRE', KEYS[1], math.ceil((capacity - tokens) / rate) + 1)
"""

# KEYS[1] bucket, ARGV: capacity, rate (tokens/s), cost.
# Returns {status, tokens left, seconds until the cost would fit}, numbers as
# strings because Redis turns a Lua number reply into an integer, dropping
# the fraction. status: 1 admitted, 0 not enough tokens yet, -1 never (the
# cost is more than the whole bucket, so waiting cannot help).
_RESERVE_SCRIPT = (
    _REFILL
    + """
local cost = tonumber(ARGV[3])
if cost > capacity then
  return {-1, tostring(tokens), '0'}
end
if tokens < cost then
  local wait = (cost - tokens) / rate
"""
    + _SAVE
    + """
  return {0, tostring(tokens), tostring(wait)}
end
tokens = tokens - cost
"""
    + _SAVE
    + """
return {1, tostring(tokens), '0'}
"""
)

# KEYS[1] bucket, ARGV: capacity, rate, refund (positive gives tokens back,
# negative takes more). Never above capacity; may go below zero (debt).
_SETTLE_SCRIPT = (
    _REFILL
    + """
tokens = math.min(capacity, tokens + tonumber(ARGV[3]))
"""
    + _SAVE
    + """
return tostring(tokens)
"""
)


def estimate_prompt_tokens(messages: list[ChatMessage]) -> int:
    """A deliberately rough, cheap estimate of the prompt's token count.

    The real count needs the model's own tokenizer, which the gateway does not
    have (Ollama tokenizes on its side, and every model's tokenizer differs).
    Roughly 4 characters per token holds for English text with common
    tokenizers; the extra 4 per message covers the role markers a chat
    template wraps around each message. Being off by 20% is fine: the estimate
    only decides admission, and settle() corrects the bucket with the model's
    reported count once it is known.
    """
    return sum(math.ceil(len(m.content) / 4) + 4 for m in messages)


@dataclass
class Reservation:
    """What reserve() took out, kept until settle()."""

    tenant: Tenant
    prompt_estimate: int
    reserved: int
    # Tokens left in the bucket right after reserving, for the response headers.
    remaining: float


class TokenBudget:
    """Reserves and settles tokens against tenants' buckets in Redis."""

    def __init__(self, client: redis.Redis) -> None:
        self._redis = client
        # register_script sends the script by its SHA-1 (EVALSHA) and only
        # sends the full text again if Redis does not have it cached, so each
        # request transmits 40 bytes, not the script.
        self._reserve = client.register_script(_RESERVE_SCRIPT)
        self._settle = client.register_script(_SETTLE_SCRIPT)

    async def reserve(
        self, tenant: Tenant, *, prompt_estimate: int, max_completion_tokens: int
    ) -> Reservation:
        """Take the request's estimated cost from the bucket, or refuse it.

        Raises GatewayError: 429 when the bucket is short (with Retry-After) or
        the request could never fit; 503 when Redis cannot be reached, because
        an unmetered gateway is worse than an unavailable one (ADR-004).
        """
        cost = prompt_estimate + max_completion_tokens
        try:
            status, tokens, wait = await self._reserve(
                keys=[_bucket_key(tenant)], args=_bucket_args(tenant, cost)
            )
        except RedisError as exc:
            raise _budget_unavailable() from exc

        status = int(status)
        if status == 1:
            return Reservation(tenant, prompt_estimate, cost, float(tokens))

        headers = _limit_headers(tenant, float(tokens))
        if status == -1:
            record_budget_rejection(tenant.id, "request_too_large")
            # No Retry-After: waiting will not make this request fit.
            raise GatewayError(
                429,
                f"This request needs about {cost} tokens, more than the "
                f"{tenant.burst}-token burst limit for this API key. Send a "
                "shorter prompt or a lower max_tokens.",
                "tokens",
                "rate_limit_exceeded",
                headers=headers,
            )
        record_budget_rejection(tenant.id, "rate_limited")
        # Retry-After takes whole seconds; round up so a client that waits
        # exactly that long finds enough tokens.
        retry_after = max(1, math.ceil(float(wait)))
        raise GatewayError(
            429,
            f"Token rate limit reached for this API key ({tenant.tokens_per_minute} "
            f"tokens per minute). This request needs about {cost} tokens. "
            f"Try again in {retry_after} s.",
            "tokens",
            "rate_limit_exceeded",
            headers=headers | {"Retry-After": str(retry_after)},
        )

    async def settle(self, reservation: Reservation, used: int) -> None:
        """Correct the bucket once the call's real cost is known.

        Runs after the response has gone out (a background task), so a Redis
        problem here cannot fail a request the client already has. The cost
        of failing is that this one call stays charged at its reservation,
        which is logged (tenant id only) rather than raised.
        """
        refund = reservation.reserved - used
        if refund == 0:
            return
        try:
            await self._settle(
                keys=[_bucket_key(reservation.tenant)],
                args=_bucket_args(reservation.tenant, refund),
            )
        except RedisError:
            logger.warning(
                "Budget settlement failed for tenant %s; the call stays charged "
                "at its reservation",
                reservation.tenant.id,
            )


# Upstream outcomes in which the model never started generating, so nothing
# was used: the model server was unreachable, refused the request (e.g. an
# unknown model) or failed outright.
_NOTHING_GENERATED = {
    "upstream_unavailable",
    "upstream_rejected",
    "upstream_error",
    # Turned away by the admission queue (admission.py): never reached the
    # model at all.
    "queue_full",
    "queue_timeout",
}


def tokens_used(reservation: Reservation, call: ChatCallTelemetry) -> int:
    """What a finished call is charged, from what the gateway observed.

    In order of preference:
    1. The model server reported usage: prompt plus completion tokens. Exact.
    2. Answer chunks arrived but no usage (a stream without include_usage,
       or one cut short): the prompt (reported or estimated) plus one token
       per chunk, which is what Ollama sends per chunk.
    3. Nothing was generated because the upstream was unreachable, rejected
       the request or failed, or the request never got a model slot (queue
       full or wait timed out): nothing. The tenant is not charged for the
       gateway's or model server's failure.
    4. The client hung up before any answer: the prompt estimate. Closing
       the connection stops generation, but the model had started reading.
    5. Anything else (a timeout, an answer without usage): the reservation.
       The model was busy for that call and the gateway cannot tell how much,
       so it keeps what it took.
    """
    if call.input_tokens is not None and call.output_tokens is not None:
        return call.input_tokens + call.output_tokens
    prompt = reservation.prompt_estimate
    if call.input_tokens is not None:
        prompt = call.input_tokens
    if call.output_chunks > 0:
        return prompt + call.output_chunks
    if call.error_type in _NOTHING_GENERATED:
        return 0
    if call.error_type == "client_disconnected":
        return prompt
    return reservation.reserved


def rate_limit_headers(reservation: Reservation) -> dict[str, str]:
    """Headers on an admitted response telling the client where it stands."""
    return _limit_headers(reservation.tenant, reservation.remaining)


def _limit_headers(tenant: Tenant, remaining: float) -> dict[str, str]:
    # OpenAI's names for the same information, so a client that already reads
    # them to pace itself works unchanged. Remaining is shown as 0 while the
    # tenant is in debt.
    return {
        "x-ratelimit-limit-tokens": str(tenant.burst),
        "x-ratelimit-remaining-tokens": str(max(0, math.floor(remaining))),
    }


def _bucket_key(tenant: Tenant) -> str:
    return f"maf:bucket:{tenant.id}"


def _bucket_args(tenant: Tenant, amount: int) -> list[float]:
    return [tenant.burst, tenant.tokens_per_minute / 60, amount]


def _budget_unavailable() -> GatewayError:
    return GatewayError(
        503,
        "The gateway cannot check token budgets right now. Try again shortly.",
        "service_unavailable",
        "budget_unavailable",
    )
