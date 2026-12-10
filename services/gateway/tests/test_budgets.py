"""Tests for tenant API keys (tenants.py) and token budgets (budget.py).

These run against fakeredis, an in-memory Redis written in Python. With its
[lua] extra it executes Lua scripts through lupa, a real Lua interpreter, so
the token-bucket script under test is the exact text Redis would run. What
fakeredis cannot prove is behaviour under real concurrency across processes;
the script's atomicity there is Redis's guarantee, not something these tests
can show.

Time: the bucket refills from Redis's own clock (the TIME command). Rather
than sleep, tests that need time to pass move the bucket's timestamp into the
past, which is exactly what a later TIME reading would look like to the
script.
"""

import json
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import fakeredis
import httpx
import pytest
import redis.asyncio as redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from gateway import admin
from gateway.budget import estimate_prompt_tokens
from gateway.config import get_settings
from gateway.main import app
from gateway.schemas import ChatMessage
from gateway.tenants import KEY_PREFIX, TenantStore, get_redis

# Same alias as in conftest.py: a fake model server.
Handler = Callable[[httpx.Request], httpx.Response]
# The conftest fixture's type, kept loose as in the other test modules.
Telemetry = Any

REQUEST = {
    "model": "qwen2.5:7b",
    "messages": [{"role": "user", "content": "Say hello"}],
    "max_tokens": 50,
}
# 9 characters -> ceil(9 / 4) + 4 = 7 tokens, plus max_tokens 50.
RESERVED = estimate_prompt_tokens([ChatMessage(role="user", content="Say hello")]) + 50

COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1_765_000_000,
    "model": "qwen2.5:7b",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "Hello!"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
}


def answer(_: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=COMPLETION)


@pytest.fixture
async def fake_redis() -> AsyncIterator[redis.Redis]:
    client = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield client
    await client.aclose()


@pytest.fixture
def store(
    monkeypatch: pytest.MonkeyPatch, fake_redis: redis.Redis
) -> Iterator[TenantStore]:
    """Turn API keys on, backed by the in-memory Redis.

    The URL is never connected to: the get_redis override hands the route the
    fake client instead. It only has to satisfy the settings check that
    api_key mode has somewhere to look keys up.
    """
    monkeypatch.setenv("GATEWAY_AUTH_MODE", "api_key")
    monkeypatch.setenv("GATEWAY_REDIS_URL", "redis://redis.test:6379/0")
    get_settings.cache_clear()
    app.dependency_overrides[get_redis] = lambda: fake_redis
    yield TenantStore(fake_redis)
    app.dependency_overrides.pop(get_redis, None)


async def new_key(store: TenantStore, tokens_per_minute: int = 6000, **kw: int) -> str:
    await store.set_tenant("acme", tokens_per_minute=tokens_per_minute, **kw)
    return (await store.create_key("acme")).key


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def bucket_tokens(client: redis.Redis, tenant: str = "acme") -> float:
    return float(await client.hget(f"maf:bucket:{tenant}", "tokens"))


async def rewind_bucket(
    client: redis.Redis, seconds: float, tenant: str = "acme"
) -> None:
    """Make the bucket look as if it was last touched `seconds` earlier."""
    ts = float(await client.hget(f"maf:bucket:{tenant}", "ts"))
    await client.hset(f"maf:bucket:{tenant}", "ts", str(ts - seconds))


# --- API keys ----------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer not-a-gateway-key"},
        {"Authorization": f"Bearer {KEY_PREFIX}wrong-but-well-formed"},
    ],
)
async def test_requests_without_a_valid_key_are_refused_before_anything_else(
    client: httpx.AsyncClient,
    use_upstream: Callable[[Handler], None],
    store: TenantStore,
    headers: dict[str, str],
) -> None:
    await new_key(store)
    calls: list[httpx.Request] = []
    use_upstream(lambda r: calls.append(r) or answer(r))

    # The body is invalid too, and it does not matter: authentication runs
    # first, so an anonymous caller learns nothing about the API.
    response = await client.post(
        "/v1/chat/completions", json={"model": ""}, headers=headers
    )

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == "invalid_api_key"
    assert calls == []


@pytest.mark.anyio
async def test_a_valid_key_is_charged_and_tagged_with_its_tenant(
    client: httpx.AsyncClient,
    use_upstream: Callable[[Handler], None],
    store: TenantStore,
    fake_redis: redis.Redis,
    telemetry: Telemetry,
) -> None:
    key = await new_key(store)
    use_upstream(answer)

    response = await client.post(
        "/v1/chat/completions", json=REQUEST, headers=bearer(key)
    )

    assert response.status_code == 200
    assert response.json() == COMPLETION
    # OpenAI's header names. Remaining is what was left after the reservation.
    assert response.headers["x-ratelimit-limit-tokens"] == "6000"
    assert int(response.headers["x-ratelimit-remaining-tokens"]) == 6000 - RESERVED
    # After the response, the reservation was settled to the real usage
    # (12 tokens). A few milliseconds of refill may have been added.
    assert 6000 - 12 <= await bucket_tokens(fake_redis) < 6000 - 12 + 1

    # The tenant is on the call's span and on its metrics.
    assert telemetry.span("chat qwen2.5:7b").attributes["gateway.tenant.id"] == "acme"
    (duration,) = telemetry.points("gen_ai.client.inference.duration")
    assert duration.attributes["gateway.tenant.id"] == "acme"


@pytest.mark.anyio
async def test_keys_are_stored_only_as_hashes_and_never_echoed(
    client: httpx.AsyncClient,
    use_upstream: Callable[[Handler], None],
    store: TenantStore,
    fake_redis: redis.Redis,
    telemetry: Telemetry,
) -> None:
    key = await new_key(store)
    use_upstream(answer)
    await client.post("/v1/chat/completions", json=REQUEST, headers=bearer(key))
    refused = await client.post(
        "/v1/chat/completions", json=REQUEST, headers=bearer(key + "x")
    )

    # Nothing in Redis (key names or values) contains the key.
    for name in await fake_redis.keys("*"):
        assert key not in name
        kind = await fake_redis.type(name)
        if kind == "hash":
            values = list((await fake_redis.hgetall(name)).values())
        elif kind == "set":
            values = list(await fake_redis.smembers(name))
        else:
            values = [await fake_redis.get(name)]
        assert all(key not in str(v) for v in values)
    # Not in the error a wrong key gets, nor in any span or metric.
    assert key not in refused.text
    for span in telemetry.spans():
        assert key not in json.dumps(dict(span.attributes or {}), default=str)
    for _, point in telemetry.all_metric_points():
        assert key not in json.dumps(dict(point.attributes), default=str)


@pytest.mark.anyio
async def test_a_revoked_key_stops_working_on_the_next_request(
    client: httpx.AsyncClient,
    use_upstream: Callable[[Handler], None],
    store: TenantStore,
) -> None:
    await store.set_tenant("acme", tokens_per_minute=6000)
    issued = await store.create_key("acme")
    use_upstream(answer)
    ok = await client.post(
        "/v1/chat/completions", json=REQUEST, headers=bearer(issued.key)
    )

    assert await store.revoke_key(issued.key_id)
    revoked = await client.post(
        "/v1/chat/completions", json=REQUEST, headers=bearer(issued.key)
    )

    assert (ok.status_code, revoked.status_code) == (200, 401)
    assert await store.revoke_key(issued.key_id) is False  # Already gone.


@pytest.mark.parametrize("bad_id", ["", "Acme", "has space", "-leading", "x" * 64])
@pytest.mark.anyio
async def test_tenant_ids_are_restricted(store: TenantStore, bad_id: str) -> None:
    # They become Redis key names and a metric label.
    with pytest.raises(ValueError, match="tenant id"):
        await store.set_tenant(bad_id, tokens_per_minute=100)


# --- Budgets -----------------------------------------------------------------


@pytest.mark.anyio
async def test_an_empty_bucket_refuses_with_retry_after_without_calling_the_model(
    client: httpx.AsyncClient,
    use_upstream: Callable[[Handler], None],
    store: TenantStore,
    telemetry: Telemetry,
) -> None:
    # 600 tokens/minute = 10 per second; the burst fits one reservation.
    key = await new_key(store, tokens_per_minute=600, burst=RESERVED)
    calls: list[httpx.Request] = []
    use_upstream(lambda r: calls.append(r) or answer(r))

    first = await client.post("/v1/chat/completions", json=REQUEST, headers=bearer(key))
    second = await client.post(
        "/v1/chat/completions", json=REQUEST, headers=bearer(key)
    )

    assert first.status_code == 200
    assert second.status_code == 429
    body = second.json()["error"]
    assert (body["type"], body["code"]) == ("tokens", "rate_limit_exceeded")
    # After the first call settled at 12 tokens, the bucket holds RESERVED - 12
    # = 45 and needs 12 more for the next 57-token reservation: 2 s at 10/s
    # (1.2 s, rounded up to whole seconds).
    assert second.headers["Retry-After"] == "2"
    assert len(calls) == 1  # The refused request never reached the model.
    # Counted for the dashboard, and not a chat call.
    (rejection,) = telemetry.points("gateway.budget.rejections")
    assert rejection.value == 1
    assert dict(rejection.attributes) == {
        "gateway.tenant.id": "acme",
        "gateway.budget.rejection_reason": "rate_limited",
    }
    assert len([s for s in telemetry.spans() if s.name.startswith("chat ")]) == 1


@pytest.mark.anyio
async def test_the_bucket_refills_with_time(
    client: httpx.AsyncClient,
    use_upstream: Callable[[Handler], None],
    store: TenantStore,
    fake_redis: redis.Redis,
) -> None:
    key = await new_key(store, tokens_per_minute=600, burst=RESERVED)
    use_upstream(answer)
    await client.post("/v1/chat/completions", json=REQUEST, headers=bearer(key))
    refused = await client.post(
        "/v1/chat/completions", json=REQUEST, headers=bearer(key)
    )

    await rewind_bucket(fake_redis, seconds=int(refused.headers["Retry-After"]))
    again = await client.post("/v1/chat/completions", json=REQUEST, headers=bearer(key))

    assert (refused.status_code, again.status_code) == (429, 200)


@pytest.mark.anyio
async def test_a_request_bigger_than_the_burst_is_refused_without_retry_after(
    client: httpx.AsyncClient,
    use_upstream: Callable[[Handler], None],
    store: TenantStore,
) -> None:
    key = await new_key(store, tokens_per_minute=6000, burst=100)
    use_upstream(answer)

    response = await client.post(
        "/v1/chat/completions", json=REQUEST | {"max_tokens": 500}, headers=bearer(key)
    )

    # Waiting cannot help, so the client is not told to wait.
    assert response.status_code == 429
    assert "Retry-After" not in response.headers
    assert "burst" in response.json()["error"]["message"]


def streamed(*events: str) -> Handler:
    """A fake upstream that streams these events (no usage) and [DONE].

    `stream=` rather than `content=`: a Response built from content is read
    eagerly, and the gateway's relay needs a body it can stream.
    """
    body = "".join(f"data: {e}\n\n" for e in events) + "data: [DONE]\n\n"
    return lambda _: httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=httpx.ByteStream(body.encode()),
    )


def delta(content: str) -> str:
    return json.dumps({"choices": [{"index": 0, "delta": {"content": content}}]})


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("handler", "stream", "charged"),
    [
        # Usage reported: exactly that.
        (answer, False, 12),
        # A stream without usage: prompt estimate + one token per chunk.
        (streamed(delta("Hel"), delta("lo"), delta("!")), True, RESERVED - 50 + 3),
        # The model server was down or refused: nothing generated, nothing owed.
        (lambda _: httpx.Response(404), False, 0),
        (lambda _: httpx.Response(500), False, 0),
        # A timeout: the model was busy but the gateway cannot say how much,
        # so the reservation stands.
        (
            lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=r)),
            False,
            RESERVED,
        ),
    ],
)
async def test_settlement_charges_what_the_call_really_used(
    client: httpx.AsyncClient,
    use_upstream: Callable[[Handler], None],
    store: TenantStore,
    fake_redis: redis.Redis,
    handler: Handler,
    stream: bool,
    charged: int,
) -> None:
    key = await new_key(store)
    use_upstream(handler)

    await client.post(
        "/v1/chat/completions", json=REQUEST | {"stream": stream}, headers=bearer(key)
    )

    # Refill during the test adds at most a fraction of a token (100/s here).
    assert 6000 - charged <= await bucket_tokens(fake_redis) < 6000 - charged + 1


@pytest.mark.anyio
async def test_an_answer_longer_than_reserved_leaves_the_tenant_in_debt(
    client: httpx.AsyncClient,
    use_upstream: Callable[[Handler], None],
    store: TenantStore,
    fake_redis: redis.Redis,
) -> None:
    # No max_tokens, so the default 512 is reserved, but the model writes 2000.
    key = await new_key(store, tokens_per_minute=600, burst=1000)
    long_answer = COMPLETION | {
        "usage": {"prompt_tokens": 9, "completion_tokens": 2000, "total_tokens": 2009}
    }
    use_upstream(lambda _: httpx.Response(200, json=long_answer))
    request = {k: v for k, v in REQUEST.items() if k != "max_tokens"}

    first = await client.post("/v1/chat/completions", json=request, headers=bearer(key))
    second = await client.post(
        "/v1/chat/completions", json=request, headers=bearer(key)
    )

    assert first.status_code == 200
    # 1000 - 2009 = about -1009: the work was done, so it is owed.
    assert await bucket_tokens(fake_redis) < -1000
    assert second.status_code == 429
    assert second.headers["x-ratelimit-remaining-tokens"] == "0"
    # Back to the 519 the next request needs: ~1528 tokens at 10/s.
    assert int(second.headers["Retry-After"]) in range(152, 155)


@pytest.mark.anyio
async def test_when_redis_is_down_requests_are_refused_not_let_through(
    client: httpx.AsyncClient,
    use_upstream: Callable[[Handler], None],
    store: TenantStore,
) -> None:
    calls: list[httpx.Request] = []
    use_upstream(lambda r: calls.append(r) or answer(r))
    # Nothing listens on port 1, so every command fails to connect. retry=0
    # skips redis-py's default retries with backoff (a few seconds in total),
    # which only make this test slow.
    down = redis.Redis(
        host="127.0.0.1",
        port=1,
        socket_connect_timeout=0.5,
        retry=Retry(NoBackoff(), 0),
    )
    app.dependency_overrides[get_redis] = lambda: down
    try:
        response = await client.post(
            "/v1/chat/completions", json=REQUEST, headers=bearer(KEY_PREFIX + "x" * 43)
        )
    finally:
        await down.aclose()

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "auth_unavailable"
    assert calls == []


def test_prompt_estimate_is_about_four_characters_per_token() -> None:
    messages = [
        ChatMessage(role="system", content="x" * 40),  # 10 + 4
        ChatMessage(role="user", content="y" * 41),  # 11 + 4 (rounded up)
    ]
    assert estimate_prompt_tokens(messages) == 29


# --- gateway-admin ------------------------------------------------------------


@pytest.mark.anyio
async def test_admin_cli_round_trip(
    store: TenantStore, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = admin.build_parser()

    async def run(*argv: str) -> tuple[int, str]:
        code = await admin.run(parser.parse_args(argv), store)
        return code, capsys.readouterr().out

    assert (await run("set-tenant", "acme", "--tokens-per-minute", "1200"))[0] == 0
    _, out = await run("create-key", "acme")
    key_id = out.split("Key id: ")[1].split()[0]
    key = out.split("store it now): ")[1].strip()
    assert key.startswith(KEY_PREFIX) and len(key) == len(KEY_PREFIX) + 43

    _, listing = await run("list")
    assert listing == f"acme: 1200 tokens/minute, burst 1200; {key_id}\n"
    assert key not in listing  # Listings show ids, never keys.

    assert (await run("revoke-key", key_id))[0] == 0
    assert (await run("revoke-key", key_id))[0] == 1
    assert await store.authenticate(key) is None
