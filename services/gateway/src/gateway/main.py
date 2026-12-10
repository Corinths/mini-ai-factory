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
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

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
    timeout: applies to connecting, each read, each write and getting a pooled
    connection. Without it, httpx's default is 5 seconds, far too short for a
    CPU model generating a long answer.
    """
    return httpx.AsyncClient(
        base_url=str(settings.upstream_base_url),
        timeout=httpx.Timeout(settings.upstream_timeout_seconds),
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


# Documents the error shape for each status in the OpenAPI schema at /docs.
ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    status: {"model": ErrorResponse} for status in (400, 502, 504)
}


@app.post("/v1/chat/completions", responses=ERROR_RESPONSES)
async def chat_completions(
    body: ChatCompletionRequest, upstream: UpstreamClient
) -> JSONResponse:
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
    if body.stream:
        # Streaming (server-sent events) is the next slice. Until then, say so
        # explicitly rather than silently returning a non-streamed answer to a
        # client that is waiting for an event stream.
        return error_response(
            400,
            "stream=true is not supported yet",
            "invalid_request_error",
            "unsupported",
        )

    # model_dump turns the validated model back into JSON-ready data. Only the
    # fields defined in ChatCompletionRequest exist on it, so only those are
    # forwarded. exclude_none leaves out optional fields the client did not set,
    # so the upstream applies its own defaults instead of receiving `null`.
    payload = body.model_dump(exclude_none=True)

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
        return error_response(
            504, "The model server did not respond in time", "upstream_timeout"
        )
    except httpx.TransportError:
        return error_response(
            502, "The model server could not be reached", "upstream_unavailable"
        )

    if response.status_code >= 500:
        return error_response(
            502,
            f"The model server failed with status {response.status_code}",
            "upstream_error",
        )
    if response.status_code >= 400:
        # Usually the client's fault as the model server sees it: an unknown
        # model name, or a parameter it rejects. The status is passed through
        # so the client learns which; the upstream's message is not, because it
        # can quote the request.
        return error_response(
            response.status_code,
            f"The model server rejected the request with status {response.status_code}",
            "invalid_request_error",
            "upstream_rejected",
        )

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
