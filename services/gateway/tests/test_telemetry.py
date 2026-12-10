"""Tests for the gateway's traces and metrics.

Same setup as test_chat_completions.py (a fake model server behind
`use_upstream`, the gateway called in-process through `client`), plus the
`telemetry` fixture from conftest.py, which reads back every span and metric
point the gateway recorded during the test.

What these tests pin down is the telemetry contract other parts of the project
rely on: the Grafana dashboard queries these metric names and attributes, and
the "no prompt text in telemetry" rule is a security property, so it gets a
test rather than a code comment.
"""

import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from opentelemetry.trace import SpanKind, StatusCode

from gateway.admission import AdmissionQueue
from gateway.main import stream_completion
from gateway.schemas import ChatCompletionRequest
from gateway.telemetry import ChatCallTelemetry, _carries_output

Handler = Callable[[httpx.Request], httpx.Response]

PRIVATE_PROMPT = "my badge PIN is 4417"
PRIVATE_ANSWER = "Noted your PIN"

REQUEST = {
    "model": "qwen2.5:7b",
    "messages": [{"role": "user", "content": PRIVATE_PROMPT}],
}

COMPLETION = {
    "id": "chatcmpl-123",
    "object": "chat.completion",
    "created": 1_765_000_000,
    "model": "qwen2.5:7b",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": PRIVATE_ANSWER},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
}


def sse(event: dict[str, Any] | str) -> bytes:
    """Encode one server-sent event the way an OpenAI-compatible server does."""
    data = event if isinstance(event, str) else json.dumps(event)
    return f"data: {data}\n\n".encode()


def chunk(
    content: str, finish_reason: str | None = None, role: str | None = None
) -> bytes:
    delta = {"content": content} | ({"role": role} if role else {})
    return sse(
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "model": "qwen2.5:7b",
            "choices": [
                {
                    "index": 0,
                    "delta": delta,
                    "finish_reason": finish_reason,
                }
            ],
        }
    )


# Shaped like a real OpenAI-compatible stream: an opening role-only event with
# no text, three events of text, and a closing event with only finish_reason.
STREAM = [
    chunk("", role="assistant"),
    chunk("Noted "),
    chunk("your "),
    chunk("PIN"),
    chunk("", finish_reason="stop"),
    # Usage-only chunk (sent because include_usage was asked for): no choices.
    sse({"id": "c1", "object": "chat.completion.chunk", "choices": [],
         "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12}}),
    sse("[DONE]"),
]  # fmt: skip


class FakeStream(httpx.AsyncByteStream):
    """A streamed upstream body that records whether the gateway closed it."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for piece in self.chunks:
            yield piece

    async def aclose(self) -> None:
        self.closed = True


def sse_response(stream: FakeStream) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=stream
    )


# Attributes every metric point of a successful call to the fake upstream has.
SUCCESS_ATTRIBUTES = {
    "gen_ai.operation.name": "chat",
    "gen_ai.provider.name": "ollama",
    "gen_ai.request.model": "qwen2.5:7b",
    "gen_ai.response.model": "qwen2.5:7b",
    "server.address": "upstream.test",
    "server.port": 80,
}


@pytest.mark.anyio
async def test_non_streamed_call_produces_chat_span_and_metrics(
    client: httpx.AsyncClient, use_upstream: Callable[[Handler], None], telemetry: Any
) -> None:
    use_upstream(lambda request: httpx.Response(200, json=COMPLETION))

    response = await client.post(
        "/v1/chat/completions", json=REQUEST | {"max_tokens": 50}
    )
    assert response.status_code == 200

    # The span: named per the GenAI conventions, a CLIENT span (the gateway is
    # the model server's client), nested inside the trace FastAPI started for
    # the incoming request. FastAPI's own telemetry makes a SERVER span for the
    # request and a "fastapi.endpoint" span for the route function; the chat
    # span is a child of the latter, so a trace view shows
    #   POST /v1/chat/completions -> fastapi.endpoint -> chat qwen2.5:7b
    span = telemetry.span("chat qwen2.5:7b")
    assert span.kind is SpanKind.CLIENT
    endpoint = telemetry.span("fastapi.endpoint")
    server = next(s for s in telemetry.spans() if s.kind is SpanKind.SERVER)
    assert span.parent is not None
    assert span.parent.span_id == endpoint.context.span_id
    assert endpoint.parent is not None
    assert endpoint.parent.span_id == server.context.span_id
    assert span.status.status_code is StatusCode.UNSET  # Not an error.
    attributes = dict(span.attributes or {})
    assert attributes == attributes | {
        "gen_ai.request.model": "qwen2.5:7b",
        "gen_ai.request.max_tokens": 50,
        "gen_ai.response.model": "qwen2.5:7b",
        "gen_ai.response.id": "chatcmpl-123",
        "gen_ai.response.finish_reasons": ("stop",),
        "gen_ai.usage.input_tokens": 9,
        "gen_ai.usage.output_tokens": 3,
        "gateway.stream": False,
    }
    assert "error.type" not in attributes

    # The metrics: one duration sample, with the low-cardinality attributes.
    [duration] = telemetry.points("gen_ai.client.inference.duration")
    assert duration.count == 1
    assert dict(duration.attributes) == SUCCESS_ATTRIBUTES | {"gateway.stream": False}

    # Tokens: per-call histograms and running totals agree with `usage`.
    operation = "gen_ai.client.inference.operation"
    [input_per_call] = telemetry.points(f"{operation}.input_tokens")
    [output_total] = telemetry.points("gen_ai.client.inference.usage.output_tokens")
    assert input_per_call.sum == 9
    assert output_total.value == 3
    assert output_total.attributes["gen_ai.token.modality"] == "text"

    # Chunk timings only exist for streamed answers.
    assert telemetry.points("gen_ai.client.inference.time_to_first_chunk") == []


@pytest.mark.anyio
async def test_streamed_call_records_chunk_timings_and_tokens(
    client: httpx.AsyncClient, use_upstream: Callable[[Handler], None], telemetry: Any
) -> None:
    use_upstream(lambda request: sse_response(FakeStream(STREAM)))

    body = REQUEST | {"stream": True, "stream_options": {"include_usage": True}}
    response = await client.post("/v1/chat/completions", json=body)

    # Telemetry must not alter what the client receives.
    assert response.content == b"".join(STREAM)

    # Three events carry text: the first gives one time-to-first-chunk sample,
    # the other two give one time-per-chunk sample each. The role-only opening
    # event, the empty closing event, the usage-only event and [DONE] carry no
    # output, so per the conventions' chunk definition they are not timed.
    [first] = telemetry.points("gen_ai.client.inference.time_to_first_chunk")
    [per_chunk] = telemetry.points("gen_ai.client.inference.time_per_output_chunk")
    assert first.count == 1
    assert per_chunk.count == 2

    # Token counts come from the final usage chunk; the span ends only after
    # the whole stream was relayed.
    span = telemetry.span("chat qwen2.5:7b")
    assert span.attributes is not None
    assert span.attributes["gen_ai.usage.output_tokens"] == 3
    assert span.attributes["gen_ai.response.finish_reasons"] == ("stop",)
    assert span.attributes["gateway.stream"] is True
    [duration] = telemetry.points("gen_ai.client.inference.duration")
    assert dict(duration.attributes) == SUCCESS_ATTRIBUTES | {"gateway.stream": True}

    # Exactly four spans, and none per chunk: FastAPI's SERVER span for the
    # request, its "operation spans" for dependency resolution and the route
    # function, and the gateway's chat span. A long answer must not turn into
    # thousands of spans, which is what per-chunk "http send" spans (the older
    # contrib middleware's default) would have done. See ADR-003 section 3.
    names = sorted(s.name for s in telemetry.spans())
    assert names == [
        "POST /v1/chat/completions",
        "chat qwen2.5:7b",
        "fastapi.dependencies",
        "fastapi.endpoint",
    ]


def raise_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("model too slow", request=request)


def raise_connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("handler", "error_type"),
    [
        (raise_timeout, "upstream_timeout"),
        (raise_connect_error, "upstream_unavailable"),
        (lambda request: httpx.Response(500, text="boom"), "upstream_error"),
        (lambda request: httpx.Response(404, json={}), "upstream_rejected"),
    ],
)
async def test_failures_record_error_type_without_client_model_name(
    client: httpx.AsyncClient,
    use_upstream: Callable[[Handler], None],
    telemetry: Any,
    handler: Handler,
    error_type: str,
    stream: bool,
) -> None:
    use_upstream(handler)

    await client.post("/v1/chat/completions", json=REQUEST | {"stream": stream})

    # The span is marked as an error, with the same code the client got.
    span = telemetry.span("chat qwen2.5:7b")
    assert span.status.status_code is StatusCode.ERROR
    assert span.attributes is not None
    assert span.attributes["error.type"] == error_type
    # The span still says which model was asked for: one record, no
    # cardinality cost, and it is what someone debugging needs.
    assert span.attributes["gen_ai.request.model"] == "qwen2.5:7b"

    # The metric carries error.type, but not the model name: the upstream did
    # not accept it, so it could be any string a client made up, and each
    # distinct value would become a new time series in Prometheus.
    [duration] = telemetry.points("gen_ai.client.inference.duration")
    assert duration.attributes["error.type"] == error_type
    assert "gen_ai.request.model" not in duration.attributes


@pytest.mark.anyio
async def test_unparseable_answer_is_an_upstream_error(
    client: httpx.AsyncClient, use_upstream: Callable[[Handler], None], telemetry: Any
) -> None:
    use_upstream(lambda request: httpx.Response(200, text="<html>proxy</html>"))

    await client.post("/v1/chat/completions", json=REQUEST)

    [duration] = telemetry.points("gen_ai.client.inference.duration")
    assert duration.attributes["error.type"] == "upstream_error"


@pytest.mark.anyio
async def test_client_disconnect_mid_stream_is_recorded(telemetry: Any) -> None:
    # httpx's in-process test transport always reads a response to the end,
    # so it cannot hang up halfway. Instead this test drives the streaming
    # function directly and does what Starlette does when a client
    # disconnects: it stops iterating the body and closes the generator.
    upstream_body = FakeStream(STREAM)
    upstream = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: sse_response(upstream_body)),
        base_url="http://upstream.test/v1",
    )
    request = ChatCompletionRequest.model_validate(REQUEST | {"stream": True})
    call = ChatCallTelemetry(
        request, provider_name="ollama", server_address="upstream.test", server_port=80
    )

    admission = AdmissionQueue(slots=1, max_depth=1, timeout_seconds=1)
    slot, _ = await admission.acquire(None)

    response = await stream_completion(request.model_dump(), upstream, call, slot)
    body = response.body_iterator  # type: ignore[attr-defined]
    await anext(body)  # The client receives one chunk...
    await body.aclose()  # ...then goes away.

    # The model slot was given back, so the next request is not left waiting.
    assert admission.in_use == 0

    span = telemetry.span("chat qwen2.5:7b")
    assert span.attributes is not None
    assert span.attributes["error.type"] == "client_disconnected"
    # The upstream was closed, which is what stops the model generating.
    assert upstream_body.closed
    await upstream.aclose()


@pytest.mark.anyio
async def test_no_prompt_or_answer_text_in_any_telemetry(
    client: httpx.AsyncClient, use_upstream: Callable[[Handler], None], telemetry: Any
) -> None:
    # One of each path: a JSON answer, a streamed answer, and a failure.
    responses = iter(
        [
            httpx.Response(200, json=COMPLETION),
            sse_response(FakeStream(STREAM)),
            httpx.Response(400, json={"error": f"bad: {PRIVATE_PROMPT}"}),
        ]
    )
    use_upstream(lambda request: next(responses))
    await client.post("/v1/chat/completions", json=REQUEST)
    await client.post("/v1/chat/completions", json=REQUEST | {"stream": True})
    await client.post("/v1/chat/completions", json=REQUEST)

    # Gather every string the telemetry holds: span names, status messages,
    # attribute values, event names and attributes (including the HTTP server
    # and client spans from the instrumentation libraries), and every metric
    # point's attributes.
    recorded: list[str] = []
    for span in telemetry.spans():
        recorded += [span.name, str(span.status.description)]
        recorded += [f"{k}={v}" for k, v in (span.attributes or {}).items()]
        for event in span.events:
            recorded.append(event.name)
            recorded += [f"{k}={v}" for k, v in (event.attributes or {}).items()]
    for name, point in telemetry.all_metric_points():
        recorded += [name] + [f"{k}={v}" for k, v in point.attributes.items()]

    assert len(telemetry.spans()) >= 3  # Sanity: there was telemetry to check.
    text = "\n".join(recorded)
    for secret in ("4417", "badge", PRIVATE_ANSWER, "your"):
        assert secret not in text


@pytest.mark.anyio
async def test_health_checks_are_not_traced(
    client: httpx.AsyncClient, telemetry: Any
) -> None:
    response = await client.get("/healthz")

    assert response.status_code == 200
    assert telemetry.spans() == []


@pytest.mark.parametrize(
    ("delta", "is_chunk"),
    [
        ({"content": "Hi"}, True),
        ({"reasoning_content": "Let me think"}, True),
        ({"reasoning": "Let me think"}, True),
        ({"refusal": "I can't help with that"}, True),
        ({"tool_calls": [{"index": 0, "function": {"name": "f"}}]}, True),
        ({"role": "assistant", "content": ""}, False),
        ({"content": None}, False),
        ({}, False),
        ({"tool_calls": []}, False),
    ],
)
def test_only_events_with_new_output_count_as_chunks(
    delta: dict[str, Any], is_chunk: bool
) -> None:
    """The conventions' definition of a chunk: new, non-empty output only."""
    assert _carries_output({"index": 0, "delta": delta}) is is_chunk
    assert _carries_output("not a choice") is False
    assert _carries_output({"index": 0, "delta": "not a dict"}) is False
