"""Gateway HTTP application.

The gateway is the single front door to the model. Clients speak OpenAI's Chat
Completions API to it; it validates the request and forwards it to an
OpenAI-compatible model server (Ollama on a laptop, vLLM or a hosted API later),
then returns the upstream's answer. Today it is a validating proxy. Each later
slice adds one concern at this choke point instead of inside every client:
telemetry, per-tenant API keys and token budgets, batching, guardrails.

Request path for `POST /v1/chat/completions`:

    client -> FastAPI validation (schemas.ChatCompletionRequest)
           -> chat_completions() -> shared httpx.AsyncClient
           -> upstream POST {upstream_base_url}/chat/completions
           -> upstream JSON validated (schemas.ChatCompletionResponse) -> client

Run locally with `uv run uvicorn gateway.main:app --reload` (with Ollama
running; see docs/walkthroughs/phase-1-gateway.md). Interactive API docs are
then at http://127.0.0.1:8000/docs.
Rationale: docs/adr/002-gateway-proxies-openai-compatible-upstream.md.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ValidationError
from starlette.background import BackgroundTask

from gateway.config import Settings, get_settings
from gateway.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ErrorDetail,
    ErrorResponse,
)


def build_upstream_client(settings: Settings) -> httpx.AsyncClient:
    """Create the one HTTP client the gateway uses to reach the model server.

    One client for the whole process, not one per request: an AsyncClient keeps
    a pool of open TCP connections, so consecutive requests reuse a connection
    instead of paying a new TCP (and later TLS) handshake each time. Creating a
    client per request throws that pool away every time.

    base_url: requests are made with relative paths ("/chat/completions") and
    httpx joins them onto the configured ".../v1".
    timeout: httpx's default is 5 seconds for everything, far too short for a
    CPU model generating a long answer. Here, reading, writing and waiting for
    a pooled connection get the long upstream timeout, while establishing the
    TCP connection gets a short one, so "the model server is down" is detected
    in seconds instead of minutes. Note the read timeout is per read, not per
    request: a stream that keeps sending tokens never hits it, only one that
    goes silent for that long.
    """
    return httpx.AsyncClient(
        base_url=str(settings.upstream_base_url),
        timeout=httpx.Timeout(
            settings.upstream_timeout_seconds,
            connect=settings.upstream_connect_timeout_seconds,
        ),
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Startup and shutdown for the whole process.

    Code before `yield` runs once when the server starts, code after it once
    when it stops. Opening the client here and closing it on shutdown means
    open connections are released cleanly instead of being left for the
    garbage collector (httpx warns about unclosed clients).
    """
    app.state.upstream = build_upstream_client(get_settings())
    try:
        yield
    finally:
        await app.state.upstream.aclose()


app = FastAPI(title="mini-ai-factory gateway", lifespan=lifespan)


def get_upstream(request: Request) -> httpx.AsyncClient:
    """FastAPI dependency that hands a route the shared upstream client.

    Routes ask for the client through `Depends(get_upstream)` instead of
    reading a module global. That indirection is what makes the route testable:
    a test replaces this dependency with a client whose transport is a fake
    model server (see tests/test_chat_completions.py), and the route code runs
    unchanged.
    """
    return request.app.state.upstream


# `Annotated[..., Depends(...)]` is FastAPI's recommended form: the type checker
# sees an httpx.AsyncClient, and FastAPI sees how to provide it.
UpstreamClient = Annotated[httpx.AsyncClient, Depends(get_upstream)]


def error_response(
    status_code: int, message: str, error_type: str, code: str | None = None
) -> JSONResponse:
    """Build an error in OpenAI's `{"error": {...}}` shape.

    OpenAI client libraries parse this shape into typed exceptions, so a client
    pointed at the gateway sees gateway errors the same way it sees API errors.
    Messages are written by the gateway, never copied from the upstream or
    from the request: an upstream error body can echo prompt text, and the
    project rule is that prompt text never leaves the request/response path in
    logs or error messages.
    """
    body = ErrorResponse(error=ErrorDetail(message=message, type=error_type, code=code))
    return JSONResponse(status_code=status_code, content=body.model_dump())


@app.exception_handler(RequestValidationError)
async def handle_validation_error(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Turn FastAPI's 422 validation errors into OpenAI-style 400s.

    FastAPI's default 422 body includes each offending `input` value, which for
    this API is the prompt itself. This handler reports only where the problem
    is (`loc`) and what is wrong (`msg`), e.g.
    "body.messages.0.role: Input should be 'system', 'user' or 'assistant'".
    400 rather than 422 because that is what OpenAI returns for a bad request,
    and clients branch on it.
    """
    problems = "; ".join(
        f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
        for err in exc.errors()
    )
    return error_response(400, f"Invalid request: {problems}", "invalid_request_error")


class HealthResponse(BaseModel):
    """Body of the `/healthz` response.

    `Literal["ok"]` makes "ok" the only valid value, so FastAPI rejects any
    other output and the OpenAPI schema documents the exact contract.
    """

    status: Literal["ok"]


@app.get("/healthz")
async def healthz() -> HealthResponse:
    """Liveness probe: the process is up and serving requests.

    Deliberately checks no dependencies (model server, Redis). If it did, an
    outage in one of them would make Kubernetes restart healthy gateway pods.
    Dependency checks belong in a separate readiness endpoint.

    `async def` is the project default: handlers run on the event loop, so they
    must never make blocking calls (Ruff's ASYNC rules flag the common ones).
    The return annotation doubles as FastAPI's response model.
    """
    return HealthResponse(status="ok")


# Documents each response shape in the OpenAPI schema at /docs. The route
# returns Response objects directly (JSON or an event stream), so FastAPI cannot
# infer the 200 schema from the return annotation and is told it here instead.
OPENAPI_RESPONSES: dict[int | str, dict[str, object]] = {
    200: {"model": ChatCompletionResponse},
    **{status: {"model": ErrorResponse} for status in (400, 502, 504)},
}


@app.post("/v1/chat/completions", responses=OPENAPI_RESPONSES)
async def chat_completions(
    body: ChatCompletionRequest, upstream: UpstreamClient
) -> Response:
    """OpenAI-compatible chat completion, forwarded to the upstream model server.

    By the time this function runs, FastAPI has already parsed and validated
    the JSON body into `body`; an invalid request never reaches this line.

    Why `async def` matters here more than anywhere else: a CPU model can take
    20+ seconds to answer. `await upstream.post(...)` hands control back to the
    event loop while waiting, so one gateway process keeps serving other
    requests (health checks, other tenants) during that wait. A blocking call
    (e.g. `requests.post`) would freeze every request on this worker for the
    full 20 seconds.
    """
    # model_dump turns the validated model back into JSON-ready data. Only the
    # fields defined in ChatCompletionRequest exist on it, so only those are
    # forwarded. exclude_none leaves out optional fields the client did not set,
    # so the upstream applies its own defaults instead of receiving `null`.
    payload = body.model_dump(exclude_none=True)

    if body.stream:
        return await stream_completion(payload, upstream)

    # Each failure mode maps to a distinct status, so a client (and later a
    # dashboard) can tell "the model is slow" from "the model is down" from
    # "the model rejected the request":
    #   504 Gateway Timeout  - upstream did not answer in time
    #   502 Bad Gateway      - upstream unreachable, failed, or answered with garbage
    #   upstream 4xx         - same status passed through (e.g. 404 unknown model)
    # Order matters: TimeoutException is a subclass of TransportError, so it
    # must be caught first or every timeout would be reported as a 502.
    try:
        response = await upstream.post("/chat/completions", json=payload)
    except httpx.TimeoutException:
        return upstream_timeout_error()
    except httpx.TransportError:
        return upstream_unreachable_error()

    if response.status_code >= 400:
        return upstream_status_error(response.status_code)

    # Validate what came back before handing it on. If the upstream returns
    # something that is not a chat completion (a proxy's HTML error page, a
    # changed API), the client gets a clear 502 instead of a confusing body.
    try:
        completion = ChatCompletionResponse.model_validate_json(response.content)
    except ValidationError:
        return error_response(
            502, "The model server returned an unexpected response", "upstream_error"
        )

    # exclude_unset returns exactly the fields the upstream sent: if it left out
    # `usage`, the client does not suddenly see `"usage": null`. Extra fields the
    # upstream added (allowed by the response model) are kept, and nulls inside
    # `choices` (e.g. `"logprobs": null`) are preserved as sent.
    return JSONResponse(content=completion.model_dump(exclude_unset=True))


def upstream_timeout_error() -> JSONResponse:
    """504: the upstream accepted the connection but did not answer in time."""
    return error_response(
        504, "The model server did not respond in time", "upstream_timeout"
    )


def upstream_unreachable_error() -> JSONResponse:
    """502: the upstream could not be reached at all (not running, DNS, refused)."""
    return error_response(
        502, "The model server could not be reached", "upstream_unavailable"
    )


def upstream_status_error(status_code: int) -> JSONResponse:
    """Map an upstream 4xx/5xx status to the error the client sees.

    5xx: the model server broke, which is not the client's fault, so the client
    gets 502 Bad Gateway. 4xx: usually the client's fault as the model server
    sees it (an unknown model name, a parameter it rejects), so the status is
    passed through and the client learns which. The upstream's own message is
    never passed on, because it can quote the request.
    """
    if status_code >= 500:
        return error_response(
            502, f"The model server failed with status {status_code}", "upstream_error"
        )
    return error_response(
        status_code,
        f"The model server rejected the request with status {status_code}",
        "invalid_request_error",
        "upstream_rejected",
    )


def sse_error_event(message: str, error_type: str) -> bytes:
    """One server-sent event carrying an OpenAI-style error.

    Used when the upstream fails after the stream has started. By then the
    gateway has already sent `200 OK` and the response headers, and HTTP has
    no way to change the status mid-body, so the error travels in-band, the
    way OpenAI's own API reports mid-stream failures. An SSE event is a
    `data: ...` line followed by a blank line.
    """
    body = ErrorResponse(error=ErrorDetail(message=message, type=error_type))
    return f"data: {body.model_dump_json()}\n\n".encode()


async def stream_completion(
    payload: dict[str, object], upstream: httpx.AsyncClient
) -> Response:
    """Relay a streamed completion from the upstream as server-sent events.

    Why streaming exists: a non-streamed answer arrives all at once after the
    model has generated every token, which on a laptop CPU can be 20+ seconds
    of nothing. Streaming sends each few tokens as they are generated, so the
    user sees text within a second or two. That gap, time to first token
    (TTFT), is one of the latency numbers Phase 1 measures, and it only exists
    once responses stream.

    The work happens in two steps, and the split is the important design point:

    1. Before returning anything, open the upstream stream and read only its
       status line and headers. If the upstream is down, times out or rejects
       the request, the client still gets a proper HTTP error status (502, 504,
       4xx), exactly as in the non-streamed path.
    2. Only once the upstream has said 200 does the gateway return a
       StreamingResponse, which commits to `200 OK` and then forwards bytes as
       they arrive. From this point an error can only be reported in-band
       (see sse_error_event).

    Opening the stream inside the generator instead would be simpler, but every
    failure, even "model server not running", would then arrive as a 200 with
    an error buried in the body.
    """
    # build_request + send(stream=True) instead of `async with upstream.stream()`:
    # the context-manager form would close the upstream response when this
    # function returns, before Starlette has read a single byte from it.
    # Here the response stays open until `relay` (below) closes it.
    request = upstream.build_request("POST", "/chat/completions", json=payload)
    try:
        response = await upstream.send(request, stream=True)
    except httpx.TimeoutException:
        return upstream_timeout_error()
    except httpx.TransportError:
        return upstream_unreachable_error()

    if response.status_code >= 400:
        # The body is not needed (it is never passed on), but the response
        # must still be closed to return its connection to the pool.
        await response.aclose()
        return upstream_status_error(response.status_code)

    async def relay() -> AsyncIterator[bytes]:
        """Forward the upstream's bytes to the client as they arrive.

        aiter_raw yields bytes as they come off the socket, with no buffering
        or re-parsing, so the gateway adds almost nothing to TTFT. Upstream
        events are passed through unchanged: they are already in OpenAI's
        `data: {...}` chunk format, ending with `data: [DONE]`. Later slices
        that must read the tokens (usage telemetry, Phase 3 output filters)
        will parse events here instead of passing raw bytes.
        """
        try:
            async for chunk in response.aiter_raw():
                yield chunk
        except httpx.TimeoutException:
            yield sse_error_event(
                "The model server stopped responding", "upstream_timeout"
            )
        except httpx.TransportError:
            yield sse_error_event(
                "The model server connection was lost", "upstream_error"
            )
        finally:
            # Runs on normal completion, on error, and when the client hangs
            # up mid-answer (Starlette then cancels this generator). Closing
            # the upstream connection is what tells Ollama to stop generating;
            # without it, an abandoned request keeps burning CPU, and later
            # GPU time and tenant budget, for an answer nobody will read.
            await response.aclose()

    return StreamingResponse(
        relay(),
        media_type="text/event-stream",
        headers={
            # Event streams must not be cached or buffered by anything between
            # the gateway and the client, or tokens arrive in bursts.
            # X-Accel-Buffering is the de facto header that tells reverse
            # proxies such as nginx not to buffer this response.
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
        # Belt and braces: if the client disconnects before the generator ever
        # starts, its `finally` never runs, so close the upstream response here
        # too. aclose() is safe to call twice.
        background=BackgroundTask(response.aclose),
    )
