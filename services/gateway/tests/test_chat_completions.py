"""Tests for `POST /v1/chat/completions`.

No real model server runs in these tests. Instead the gateway's upstream client
is swapped for one whose transport is `httpx.MockTransport`: a plain function
that receives each outgoing request and returns a canned response, in-process.
That lets every branch run in milliseconds, including the ones a live model
cannot easily produce on demand (timeouts, a 500, a garbage body), and lets the
tests assert on exactly what the gateway sent upstream.

How the swap works: the route gets its client from the `get_upstream`
dependency. `app.dependency_overrides[get_upstream]` tells FastAPI to call the
override instead, for as long as the override is set. The fixture below
removes it after each test so tests cannot leak into each other.
"""

import json
from collections.abc import AsyncIterator, Callable, Iterator

import httpx
import pytest

from gateway.main import app, get_upstream

# A type alias for "a fake model server": takes the request the gateway sent,
# returns the response the gateway will receive.
Handler = Callable[[httpx.Request], httpx.Response]

VALID_REQUEST = {
    "model": "qwen2.5:7b",
    "messages": [{"role": "user", "content": "Say hello"}],
}

# What Ollama's OpenAI-compatible endpoint returns for a short completion,
# trimmed to the fields that matter.
UPSTREAM_COMPLETION = {
    "id": "chatcmpl-123",
    "object": "chat.completion",
    "created": 1_765_000_000,
    "model": "qwen2.5:7b",
    "system_fingerprint": "fp_ollama",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "Hello!"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
}


@pytest.fixture
def use_upstream() -> Iterator[Callable[[Handler], None]]:
    """Return a function that installs a fake model server for one test.

    Usage inside a test: `use_upstream(handler)`. The fixture is a factory
    rather than a fixed fake so each test states, right where it is read, what
    the upstream does in that scenario.
    """

    def install(handler: Handler) -> None:
        # Same base_url shape as production, so path joining is exercised too.
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://upstream.test/v1"
        )
        app.dependency_overrides[get_upstream] = lambda: client

    yield install
    app.dependency_overrides.clear()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client that calls the gateway in-process (no server, no socket)."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://gateway.test"
    ) as c:
        yield c


@pytest.mark.anyio
async def test_forwards_validated_request_and_returns_completion(
    client: httpx.AsyncClient, use_upstream: Callable[[Handler], None]
) -> None:
    sent: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=UPSTREAM_COMPLETION)

    use_upstream(upstream)
    response = await client.post(
        "/v1/chat/completions", json=VALID_REQUEST | {"temperature": 0.2}
    )

    assert response.status_code == 200
    # The upstream's answer comes back intact, including a field the gateway
    # does not model (system_fingerprint).
    assert response.json() == UPSTREAM_COMPLETION

    # Exactly one upstream call, to base_url + /chat/completions.
    assert len(sent) == 1
    assert sent[0].method == "POST"
    assert sent[0].url == "http://upstream.test/v1/chat/completions"
    # Unset optional fields are omitted (not sent as null); stream defaults to false.
    assert json.loads(sent[0].content) == VALID_REQUEST | {
        "temperature": 0.2,
        "stream": False,
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("body", "where"),
    [
        # Field not in the allow-list: rejected, never forwarded.
        (VALID_REQUEST | {"logit_bias": {"50256": -100}}, "logit_bias"),
        # Role outside system/user/assistant.
        ({"model": "m", "messages": [{"role": "tool", "content": "x"}]}, "role"),
        # Empty conversation.
        ({"model": "m", "messages": []}, "messages"),
        # Out-of-range sampling parameter.
        (VALID_REQUEST | {"temperature": 5}, "temperature"),
        # Missing model.
        ({"messages": VALID_REQUEST["messages"]}, "model"),
    ],
)
async def test_invalid_requests_are_rejected_before_any_upstream_call(
    client: httpx.AsyncClient,
    use_upstream: Callable[[Handler], None],
    body: dict[str, object],
    where: str,
) -> None:
    def upstream(request: httpx.Request) -> httpx.Response:
        raise AssertionError("an invalid request must never reach the model server")

    use_upstream(upstream)
    response = await client.post("/v1/chat/completions", json=body)

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert where in error["message"]


@pytest.mark.anyio
async def test_validation_errors_do_not_echo_the_prompt(
    client: httpx.AsyncClient, use_upstream: Callable[[Handler], None]
) -> None:
    # FastAPI's default 422 body would include this text as the `input` value.
    private_prompt = "my account number is 12345"
    use_upstream(lambda request: httpx.Response(200, json=UPSTREAM_COMPLETION))

    response = await client.post(
        "/v1/chat/completions",
        json={"model": "m", "messages": [{"role": "robot", "content": private_prompt}]},
    )

    assert response.status_code == 400
    assert private_prompt not in response.text


def raise_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("model too slow", request=request)


def raise_connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("handler", "status", "error_type"),
    [
        # Upstream accepted the connection but never answered.
        (raise_timeout, 504, "upstream_timeout"),
        # Upstream not running (e.g. Ollama not started).
        (raise_connect_error, 502, "upstream_unavailable"),
        # Upstream crashed while answering.
        (lambda request: httpx.Response(500, text="boom"), 502, "upstream_error"),
        # Upstream answered 200 with something that is not a chat completion.
        (
            lambda request: httpx.Response(200, text="<html>proxy error</html>"),
            502,
            "upstream_error",
        ),
        # Upstream rejected the request (Ollama returns 404 for an unknown model).
        (
            lambda request: httpx.Response(404, json={"error": "model not found"}),
            404,
            "invalid_request_error",
        ),
    ],
)
async def test_upstream_failures_map_to_distinct_errors(
    client: httpx.AsyncClient,
    use_upstream: Callable[[Handler], None],
    handler: Handler,
    status: int,
    error_type: str,
) -> None:
    use_upstream(handler)

    response = await client.post("/v1/chat/completions", json=VALID_REQUEST)

    assert response.status_code == status
    assert response.json()["error"]["type"] == error_type


@pytest.mark.anyio
async def test_upstream_error_body_is_not_passed_to_the_client(
    client: httpx.AsyncClient, use_upstream: Callable[[Handler], None]
) -> None:
    # Some servers quote the request in their error message.
    leaky = {"error": "bad request: 'Say hello' is not allowed"}
    use_upstream(lambda request: httpx.Response(400, json=leaky))

    response = await client.post("/v1/chat/completions", json=VALID_REQUEST)

    assert response.status_code == 400
    assert "Say hello" not in response.text


# --- Streaming -------------------------------------------------------------

# What an OpenAI-compatible server sends for a streamed answer: one SSE event
# per chunk of tokens, then a usage chunk (because include_usage was asked
# for), then the [DONE] sentinel. Each event is `data: <json>` + blank line.
SSE_EVENTS = [
    b'data: {"id":"c1","object":"chat.completion.chunk","choices":'
    b'[{"index":0,"delta":{"content":"Hel"}}]}\n\n',
    b'data: {"id":"c1","object":"chat.completion.chunk","choices":'
    b'[{"index":0,"delta":{"content":"lo!"}}]}\n\n',
    b'data: {"id":"c1","object":"chat.completion.chunk","choices":[],'
    b'"usage":{"prompt_tokens":9,"completion_tokens":2,"total_tokens":11}}\n\n',
    b"data: [DONE]\n\n",
]


class FakeStream(httpx.AsyncByteStream):
    """An upstream response body that arrives in pieces, like a real stream.

    Records whether the gateway closed it, which is how the tests check that
    the upstream connection is released (and the model told to stop).
    `fail_after` makes it raise mid-stream, to simulate the model server
    dying halfway through an answer.
    """

    def __init__(self, chunks: list[bytes], fail_after: int | None = None) -> None:
        self.chunks = chunks
        self.fail_after = fail_after
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for i, chunk in enumerate(self.chunks):
            if self.fail_after is not None and i == self.fail_after:
                raise httpx.RemoteProtocolError("upstream went away")
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def sse_response(stream: FakeStream) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=stream
    )


@pytest.mark.anyio
async def test_stream_relays_upstream_events_unchanged(
    client: httpx.AsyncClient, use_upstream: Callable[[Handler], None]
) -> None:
    stream = FakeStream(SSE_EVENTS)
    sent: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return sse_response(stream)

    use_upstream(upstream)
    body = VALID_REQUEST | {"stream": True, "stream_options": {"include_usage": True}}
    response = await client.post("/v1/chat/completions", json=body)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    # Byte-for-byte the upstream's events, in order.
    assert response.content == b"".join(SSE_EVENTS)
    # stream and stream_options were forwarded upstream.
    forwarded = json.loads(sent[0].content)
    assert forwarded["stream"] is True
    assert forwarded["stream_options"] == {"include_usage": True}
    # The upstream response was closed once the stream finished.
    assert stream.closed


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("handler", "status", "error_type"),
    [
        (raise_timeout, 504, "upstream_timeout"),
        (raise_connect_error, 502, "upstream_unavailable"),
        (
            lambda request: httpx.Response(503, text="loading model"),
            502,
            "upstream_error",
        ),
        (
            lambda request: httpx.Response(404, json={"error": "nope"}),
            404,
            "invalid_request_error",
        ),
    ],
)
async def test_stream_failures_before_first_byte_are_real_http_errors(
    client: httpx.AsyncClient,
    use_upstream: Callable[[Handler], None],
    handler: Handler,
    status: int,
    error_type: str,
) -> None:
    # The point of opening the upstream stream before returning: a failure the
    # gateway can see up front still produces a proper status, not a 200.
    use_upstream(handler)

    response = await client.post(
        "/v1/chat/completions", json=VALID_REQUEST | {"stream": True}
    )

    assert response.status_code == status
    assert response.json()["error"]["type"] == error_type


@pytest.mark.anyio
async def test_stream_failure_mid_answer_is_reported_in_band(
    client: httpx.AsyncClient, use_upstream: Callable[[Handler], None]
) -> None:
    # Two events arrive, then the upstream dies.
    stream = FakeStream(SSE_EVENTS, fail_after=2)
    use_upstream(lambda request: sse_response(stream))

    response = await client.post(
        "/v1/chat/completions", json=VALID_REQUEST | {"stream": True}
    )

    # Headers were already sent as 200, so the error arrives as a final event.
    assert response.status_code == 200
    events = [e for e in response.content.split(b"\n\n") if e]
    assert events[:2] == [e.removesuffix(b"\n\n") for e in SSE_EVENTS[:2]]
    last = json.loads(events[-1].removeprefix(b"data: "))
    assert last["error"]["type"] == "upstream_error"
    assert stream.closed
