"""Gateway HTTP application.

The gateway is the single front door to the model. Clients speak OpenAI's Chat
Completions API to it; it validates the request and forwards it to an
OpenAI-compatible model server (Ollama on a laptop, vLLM or a hosted API later),
then returns the upstream's answer. It is a validating proxy that also
measures every call (traces and metrics, see telemetry.py) and charges it to
the calling tenant's token budget (tenants.py, budget.py). Each slice adds one
concern at this choke point instead of inside every client: telemetry, keys
and budgets, a fair queue for the model's slots (admission.py), then
guardrails.

Request path for `POST /v1/chat/completions`:

    client -> tenants.current_tenant: API key -> tenant (401 if not valid)
           -> FastAPI validation (schemas.ChatCompletionRequest)
           -> chat_completions() -> budget.reserve: estimated cost taken
              from the tenant's bucket (429 if it does not fit)
           -> ChatCallTelemetry starts a span and clock
           -> admission.acquire: wait for a model slot, taking turns
              between tenants (503 if the queue is full or too slow)
           -> shared httpx.AsyncClient
           -> upstream POST {upstream_base_url}/chat/completions
           -> upstream JSON validated (schemas.ChatCompletionResponse)
           -> span ended, metrics recorded, slot released -> client
           -> after the response: budget.settle charges the real cost

Run locally with `uv run uvicorn gateway.main:app --reload` (with Ollama
running; see docs/walkthroughs/phase-1-gateway.md). Interactive API docs are
then at http://127.0.0.1:8000/docs.
Rationale: docs/adr/002-gateway-proxies-openai-compatible-upstream.md
(the proxy), docs/adr/003-telemetry-with-opentelemetry.md (telemetry),
docs/adr/004-tenant-keys-and-token-budgets-in-redis.md (keys and budgets),
and docs/adr/006-batching-as-parallel-slots-and-a-fair-queue.md (the queue).
"""

from collections.abc import AsyncIterator, MutableMapping
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

import httpx
import redis.asyncio as redis
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from pydantic import BaseModel, ValidationError
from starlette.background import BackgroundTask, BackgroundTasks

from gateway.admission import AdmissionQueue, Slot
from gateway.budget import (
    Reservation,
    TokenBudget,
    estimate_prompt_tokens,
    rate_limit_headers,
    tokens_used,
)
from gateway.config import Settings, get_settings
from gateway.errors import GatewayError
from gateway.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ErrorDetail,
    ErrorResponse,
)
from gateway.sse import SSEJSONParser
from gateway.telemetry import ChatCallTelemetry, configure_telemetry
from gateway.tenants import Tenant, current_tenant, get_redis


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

    instrument_client: wraps this one client (not every httpx client in the
    process) so each upstream call gets an HTTP client span, nested under the
    gateway's `chat` span. It also adds a `traceparent` header to the request,
    the W3C Trace Context standard: a model server that is traced itself
    (vLLM can be) would then join the same trace. Ollama ignores the header.
    """
    client = httpx.AsyncClient(
        base_url=str(settings.upstream_base_url),
        timeout=httpx.Timeout(
            settings.upstream_timeout_seconds,
            connect=settings.upstream_connect_timeout_seconds,
        ),
    )
    HTTPXClientInstrumentor.instrument_client(client)
    return client


def build_redis_client(settings: Settings) -> redis.Redis | None:
    """Create the process's Redis client, or None when auth is disabled.

    Like the upstream client, one client (and its connection pool) for the
    whole process. Creating it does not connect; the first command does, so a
    Redis that is down does not stop the gateway from starting: requests get
    503 until it is back, and /healthz keeps answering (see healthz).

    decode_responses: Redis returns bytes; this decodes them to str, which is
    what every value stored here is.
    Timeouts: redis-py waits forever by default. A Redis that accepts the
    connection and then hangs would hang every request with it, so both
    connecting and each command get 2 seconds, after which the request fails
    closed with 503. A healthy Redis on the same network answers in well under
    a millisecond. redis-py also retries a failed command a few times with
    backoff (its default), so a Redis restart of a second or two is ridden
    out; a Redis that stays down can cost each request up to a few seconds
    before its 503.
    """
    if settings.auth_mode == "disabled" or settings.redis_url is None:
        return None
    return redis.Redis.from_url(
        str(settings.redis_url),
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
    )


def build_admission_queue(settings: Settings) -> AdmissionQueue:
    """The process's one admission queue (admission.py). Off when the limit is 0."""
    return AdmissionQueue(
        slots=settings.upstream_max_concurrency,
        max_depth=settings.queue_max_depth,
        timeout_seconds=settings.queue_timeout_seconds,
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Startup and shutdown for the whole process.

    Code before `yield` runs once when the server starts, code after it once
    when it stops. Opening the client here and closing it on shutdown means
    open connections are released cleanly instead of being left for the
    garbage collector (httpx warns about unclosed clients).

    Telemetry is configured first, so the very first request is measured, and
    shut down last, after the client, so the spans of requests that finished
    during shutdown are still flushed to the collector.
    """
    settings = get_settings()
    shutdown_telemetry = configure_telemetry(settings)
    app.state.upstream = build_upstream_client(settings)
    app.state.redis = build_redis_client(settings)
    app.state.admission = build_admission_queue(settings)
    try:
        yield
    finally:
        await app.state.upstream.aclose()
        if app.state.redis is not None:
            await app.state.redis.aclose()
        shutdown_telemetry()


def is_health_check(scope: MutableMapping[str, Any]) -> bool:
    """True for /healthz requests, which get no telemetry at all.

    Docker and Kubernetes call /healthz every few seconds. Tracing those calls
    would bury real requests in Tempo, and counting them would skew the HTTP
    latency histogram towards "fast", hiding how slow real requests are.
    """
    return scope.get("path") == "/healthz"


# FastAPI's built-in OpenTelemetry support (FastAPI 0.16x) does the server
# side of HTTP telemetry for every route: one SERVER span per incoming request
# (method, route, status code) and the standard HTTP metrics
# `http.server.request.duration` and `http.server.active_requests`; the latter
# is the dashboard's "requests in flight". It records through the global
# providers, and stays dormant until configure_telemetry() installs real ones.
#
# operation_spans (default on): child spans for the route function, its
# dependency resolution and its background tasks, so a trace shows where time
# inside the gateway went, not only the total.
# logs=False: FastAPI would otherwise turn request validation failures into
# OpenTelemetry log records that include the invalid input values. For this
# API those values are the prompt, so the feature is off (no log pipeline is
# configured today, but this keeps it off if one is added).
# auto_configure=False: FastAPI can also build its own OTLP exporters when the
# FASTAPI_OTEL_AUTO_CONFIGURE env var is true. configure_telemetry() is the one
# place exporters are set up; saying False here (which beats the env var)
# keeps a stray variable from adding a second set that exports everything
# twice.
# exclude: health checks, see is_health_check.
# Rationale: docs/adr/003-telemetry-with-opentelemetry.md §3.
app = FastAPI(
    title="mini-ai-factory gateway",
    lifespan=lifespan,
    telemetry={"logs": False, "auto_configure": False, "exclude": is_health_check},
)


def get_upstream(request: Request) -> httpx.AsyncClient:
    """FastAPI dependency that hands a route the shared upstream client.

    Routes ask for the client through `Depends(get_upstream)` instead of
    reading a module global. That indirection is what makes the route testable:
    a test replaces this dependency with a client whose transport is a fake
    model server (see tests/test_chat_completions.py), and the route code runs
    unchanged.
    """
    return request.app.state.upstream


# Used when the app runs without its lifespan (tests that do not set one up):
# no limit, so requests go straight through.
_NO_QUEUE = AdmissionQueue(slots=0, max_depth=0, timeout_seconds=1)


def get_admission(request: Request) -> AdmissionQueue:
    """FastAPI dependency: the shared admission queue (tests replace it)."""
    return getattr(request.app.state, "admission", _NO_QUEUE)


# `Annotated[..., Depends(...)]` is FastAPI's recommended form: the type checker
# sees an httpx.AsyncClient, and FastAPI sees how to provide it.
UpstreamClient = Annotated[httpx.AsyncClient, Depends(get_upstream)]
# Same pattern for settings: the cached Settings object, overridable in tests.
GatewaySettings = Annotated[Settings, Depends(get_settings)]
# The calling tenant (None when auth is disabled), and the Redis client its
# budget lives in. See tenants.py.
CurrentTenant = Annotated[Tenant | None, Depends(current_tenant)]
RedisClient = Annotated[redis.Redis | None, Depends(get_redis)]
Admission = Annotated[AdmissionQueue, Depends(get_admission)]


def error_response(
    status_code: int,
    message: str,
    error_type: str,
    code: str | None = None,
    headers: dict[str, str] | None = None,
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
    return JSONResponse(
        status_code=status_code, content=body.model_dump(), headers=headers
    )


@app.exception_handler(GatewayError)
async def handle_gateway_error(request: Request, exc: GatewayError) -> JSONResponse:
    """Send a GatewayError (401, 429, 503 ...) as an OpenAI-style error."""
    return error_response(
        exc.status_code, exc.message, exc.error_type, exc.code, exc.headers
    )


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
    **{status: {"model": ErrorResponse} for status in (400, 401, 429, 502, 503, 504)},
}


@app.post("/v1/chat/completions", responses=OPENAPI_RESPONSES)
async def chat_completions(
    body: ChatCompletionRequest,
    upstream: UpstreamClient,
    settings: GatewaySettings,
    tenant: CurrentTenant,
    redis_client: RedisClient,
    admission: Admission,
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

    `tenant` is resolved before `body` is validated (FastAPI runs the
    dependency first), so a request without a valid key gets 401 no matter
    what its body holds.
    """
    # Budget first: a request the tenant cannot afford is refused before it
    # costs anything, and is not a chat call (no chat span, no gen_ai
    # metrics; the HTTP server span records the 429, and
    # gateway.budget.rejections counts it). reserve() raises GatewayError,
    # which handle_gateway_error turns into the 429 or 503.
    budget: TokenBudget | None = None
    reservation: Reservation | None = None
    if tenant is not None and redis_client is not None:
        budget = TokenBudget(redis_client)
        reservation = await budget.reserve(
            tenant,
            prompt_estimate=estimate_prompt_tokens(body.messages),
            max_completion_tokens=body.max_tokens
            or settings.budget_default_completion_tokens,
        )

    # model_dump turns the validated model back into JSON-ready data. Only the
    # fields defined in ChatCompletionRequest exist on it, so only those are
    # forwarded. exclude_none leaves out optional fields the client did not set,
    # so the upstream applies its own defaults instead of receiving `null`.
    payload = body.model_dump(exclude_none=True)

    # Start measuring here, after validation: a request rejected by validation
    # never cost a model call, so it is not a chat call. (The HTTP server span
    # still records it, with its 400 status.) From this line on, every path
    # out of the function must end `call` exactly once with its outcome.
    call = ChatCallTelemetry(
        body,
        provider_name=settings.upstream_provider_name,
        server_address=upstream.base_url.host,
        # httpx leaves port as None when the URL uses the scheme's default.
        server_port=upstream.base_url.port
        or (443 if upstream.base_url.scheme == "https" else 80),
        tenant_id=tenant.id if tenant is not None else None,
    )

    # Wait for a model slot (admission.py). The call's clock is already
    # running, so its duration and TTFT include the wait, as the client
    # experiences it. A request the queue turns away (full, or waited too
    # long) gets 503 and is charged nothing; it still passes through the
    # budget code below, so its reservation is refunded.
    try:
        slot, waited = await admission.acquire(call_tenant_id(tenant))
    except GatewayError as exc:
        call.end(error_type=exc.code)
        response: Response = error_response(
            exc.status_code, exc.message, exc.error_type, exc.code, exc.headers
        )
    except BaseException:
        # The client hung up while waiting (CancelledError) or a bug: the
        # call ends; nothing reached the model.
        call.end(error_type="client_disconnected")
        raise
    else:
        call.record_queue_wait(waited)
        # Safety net: if anything below raises an exception nobody anticipated
        # (a bug), the call is still ended, with the exception's class name as
        # its error type, as the conventions suggest, and the model slot is
        # given back. Without this the span would never end, and so never be
        # exported. end() and release() ignore a second call, so the paths
        # that already ended the call are unaffected.
        # If a bug raises here, the reservation is not settled: the tenant
        # stays charged the estimate for that call, the conservative side to
        # err on.
        try:
            if body.stream:
                # The slot stays taken until the stream ends: the model is
                # busy for as long as it is generating (stream_completion
                # releases it).
                response = await stream_completion(payload, upstream, call, slot)
            else:
                try:
                    response = await complete(payload, upstream, call)
                finally:
                    slot.release()
        except Exception as exc:
            slot.release()
            call.end(error_type=type(exc).__qualname__)
            raise

    if budget is not None and reservation is not None:
        # Tell the client where its budget stands, in OpenAI's header names.
        # On an error response too: a failed call refunds at settle time, but
        # the client's next decision may still depend on what is left.
        response.headers.update(rate_limit_headers(reservation))
        # Settle after the response has gone out, as a background task:
        # Starlette runs it once the last byte is sent (for a stream, once
        # the relay has finished and ended the call), so the real token
        # counts are known, and the client never waits on it. A streamed
        # response already has a background task (close_if_never_started);
        # BackgroundTasks runs both, in order, so the call is certainly
        # ended before it is settled.
        tasks = BackgroundTasks()
        if response.background is not None:
            tasks.add_task(response.background)
        tasks.add_task(settle_call, budget, reservation, call)
        response.background = tasks
    return response


def call_tenant_id(tenant: Tenant | None) -> str | None:
    """The tenant id the admission queue keys its lines on (None: keys off)."""
    return tenant.id if tenant is not None else None


async def settle_call(
    budget: TokenBudget, reservation: Reservation, call: ChatCallTelemetry
) -> None:
    """Charge the tenant what the call really used (see budget.tokens_used)."""
    await budget.settle(reservation, tokens_used(reservation, call))


async def complete(
    payload: dict[str, object], upstream: httpx.AsyncClient, call: ChatCallTelemetry
) -> Response:
    """The non-streamed path: one upstream request, one JSON answer."""

    # Each failure mode maps to a distinct status, so a client (and later a
    # dashboard) can tell "the model is slow" from "the model is down" from
    # "the model rejected the request":
    #   504 Gateway Timeout  - upstream did not answer in time
    #   502 Bad Gateway      - upstream unreachable, failed, or answered with garbage
    #   upstream 4xx         - same status passed through (e.g. 404 unknown model)
    # Order matters: TimeoutException is a subclass of TransportError, so it
    # must be caught first or every timeout would be reported as a 502.
    # Each failure ends the call with the same code the client will see in
    # the error body, so the dashboard's error breakdown and the client's
    # error message always agree.
    try:
        # Inside activate(), the httpx instrumentation's client span becomes
        # a child of the chat span.
        with call.activate():
            response = await upstream.post("/chat/completions", json=payload)
    except httpx.TimeoutException:
        call.end(error_type="upstream_timeout")
        return upstream_timeout_error()
    except httpx.TransportError:
        call.end(error_type="upstream_unavailable")
        return upstream_unreachable_error()

    if response.status_code >= 400:
        call.end(error_type=upstream_status_error_type(response.status_code))
        return upstream_status_error(response.status_code)

    # Validate what came back before handing it on. If the upstream returns
    # something that is not a chat completion (a proxy's HTML error page, a
    # changed API), the client gets a clear 502 instead of a confusing body.
    try:
        completion = ChatCompletionResponse.model_validate_json(response.content)
    except ValidationError:
        call.end(error_type="upstream_error")
        return error_response(
            502, "The model server returned an unexpected response", "upstream_error"
        )

    call.record_completion(completion)
    call.end()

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


def upstream_status_error_type(status_code: int) -> str:
    """The telemetry error code for an upstream error status (see below)."""
    return "upstream_error" if status_code >= 500 else "upstream_rejected"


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
    payload: dict[str, object],
    upstream: httpx.AsyncClient,
    call: ChatCallTelemetry,
    slot: Slot,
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
        with call.activate():
            response = await upstream.send(request, stream=True)
    except httpx.TimeoutException:
        slot.release()
        call.end(error_type="upstream_timeout")
        return upstream_timeout_error()
    except httpx.TransportError:
        slot.release()
        call.end(error_type="upstream_unavailable")
        return upstream_unreachable_error()

    if response.status_code >= 400:
        slot.release()
        # The body is not needed (it is never passed on), but the response
        # must still be closed to return its connection to the pool.
        await response.aclose()
        call.end(error_type=upstream_status_error_type(response.status_code))
        return upstream_status_error(response.status_code)

    # Reads events out of the bytes as they pass, for telemetry only.
    parser = SSEJSONParser()

    async def relay() -> AsyncIterator[bytes]:
        """Forward the upstream's bytes to the client as they arrive.

        aiter_raw yields bytes as they come off the socket, with no buffering
        or re-parsing, so the gateway adds almost nothing to TTFT. Upstream
        events are passed through unchanged: they are already in OpenAI's
        `data: {...}` chunk format, ending with `data: [DONE]`.

        Each piece of bytes is also fed to the SSE parser, and every complete
        event it finds goes to telemetry (chunk timings, token counts). That
        happens before the bytes are yielded, so a chunk's arrival time is
        taken when the gateway received it, not after the client read it.
        The client still gets the original bytes; parsing never alters them.
        (Phase 3's output filters, which must be able to change or stop the
        answer, will need to forward parsed events instead.)

        `outcome` starts out as "client_disconnected" and is only changed when
        the loop finishes or the upstream fails. If the client hangs up,
        Starlette cancels this generator at its current `await` or `yield`;
        the exception that cancellation raises skips both, so the `finally`
        sees the initial value. That records disconnects without catching
        cancellation exceptions, which should always propagate.
        """
        outcome: str | None = "client_disconnected"
        try:
            async for chunk in response.aiter_raw():
                for event in parser.feed(chunk):
                    call.record_stream_event(event)
                yield chunk
            outcome = None
        except httpx.TimeoutException:
            outcome = "upstream_timeout"
            yield sse_error_event(
                "The model server stopped responding", "upstream_timeout"
            )
        except httpx.TransportError:
            outcome = "upstream_error"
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
            # The model has stopped working on this request: its slot is free.
            slot.release()
            call.end(error_type=outcome)

    async def close_if_never_started() -> None:
        """Runs after the response, however it ended (see `background` below)."""
        await response.aclose()
        slot.release()
        # A no-op if relay() already ended the call, which is the usual case.
        # It only takes effect when the client left before relay() ever ran.
        call.end(error_type="client_disconnected")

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
        # starts, its `finally` never runs, so close the upstream response and
        # end the call here too. Both are safe to call twice.
        background=BackgroundTask(close_if_never_started),
    )
