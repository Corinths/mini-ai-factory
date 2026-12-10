"""Request and response models for the OpenAI-compatible chat API.

These models are the gateway's trust boundary. Every request body is parsed
into `ChatCompletionRequest` before anything else happens, and only the parsed,
validated fields are forwarded upstream; the raw body never is. That gives
three guarantees the later phases build on:

1. Shape: a malformed request is rejected with 422 here, before it costs a
   model call.
2. Allow-list: a field the gateway does not know about is rejected, not passed
   through, so a client cannot reach model-server options the gateway has not
   reviewed (see `extra="forbid"` below).
3. Typed data: rate limiting, token budgets and guardrails later in Phase 1 and
   Phase 3 read `request.messages` as Python objects instead of re-parsing JSON.

The field names mirror OpenAI's Chat Completions API exactly, so any OpenAI
client library works against the gateway by changing only its base URL.
Only the subset this project uses is modelled; add fields deliberately.
Rationale: docs/adr/002-gateway-proxies-openai-compatible-upstream.md §3.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ChatMessage(BaseModel):
    """One turn of the conversation."""

    model_config = ConfigDict(extra="forbid")

    # "tool" messages arrive with function calling in Phase 2; until then the
    # gateway accepts only the three plain roles.
    role: Literal["system", "user", "assistant"]
    # Plain text only for now. OpenAI also allows a list of content parts
    # (text plus images); this project has no use for images, so it is not
    # accepted rather than half-supported.
    content: str


class StreamOptions(BaseModel):
    """Options that apply only when `stream` is true."""

    model_config = ConfigDict(extra="forbid")

    # Asks the upstream to send one last chunk with token counts. Without it a
    # streamed answer carries no usage at all, which matters once token budgets
    # (later in Phase 1) have to charge for streamed answers too.
    include_usage: bool = False


class ChatCompletionRequest(BaseModel):
    """Body of `POST /v1/chat/completions`."""

    # forbid: unknown fields are a 422, not silently dropped or forwarded.
    # The tradeoff: a client library that sends a field we have not modelled
    # (for example `user` or `logit_bias`) gets an error naming the field, and
    # supporting it is a one-line change here plus a review of what it does.
    model_config = ConfigDict(extra="forbid")

    # Name of the model on the upstream server, e.g. "qwen2.5:7b" for Ollama.
    # max_length: real model names are a few dozen characters. The name is
    # copied into telemetry (span name and attributes), so without a cap a
    # client could make every span carry megabytes of text of its choosing.
    model: str = Field(min_length=1, max_length=256)
    # min_length=1: an empty conversation is a client bug, so reject it here
    # instead of paying for an upstream round trip to get the same error.
    messages: list[ChatMessage] = Field(min_length=1)
    # true: the answer comes back as server-sent events, one chunk per few
    # tokens, instead of one JSON body at the end. See main.stream_completion.
    stream: bool = False
    stream_options: StreamOptions | None = None
    # Optional sampling controls. None means "not sent", so the upstream's own
    # default applies; see `exclude_none=True` where the request is forwarded.
    # The bounds match OpenAI's documented ranges.
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    # Caps generated tokens. Later this is where per-tenant budgets clamp spend.
    max_tokens: int | None = Field(default=None, gt=0)
    stop: str | list[str] | None = None


class Usage(BaseModel):
    """Token counts reported by the model server for one completion.

    Kept even though the gateway only passes it through today: token counts are
    what the Phase 1 budgets charge against and what telemetry records instead
    of prompt text.
    """

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class ChatCompletionResponse(BaseModel):
    """Non-streaming response from the upstream, validated before it is returned.

    extra="allow" (the opposite of the request side, on purpose): the upstream
    may add fields such as `system_fingerprint`, and clients may rely on them.
    Validation here is about the fields the gateway depends on being present
    and well-typed, not about trimming the response.
    """

    model_config = ConfigDict(extra="allow")

    id: str
    object: Literal["chat.completion"]
    created: int
    model: str
    # Kept loosely typed: the gateway does not read choices yet, and the shape
    # differs by feature (tool calls, logprobs). Phase 3's output filters will
    # give it a strict model when they need to inspect it.
    choices: list[dict[str, object]]
    usage: Usage | None = None


class ErrorDetail(BaseModel):
    """OpenAI-style error body, so clients parse gateway errors like API errors."""

    message: str
    type: str
    code: str | None = None


class ErrorResponse(BaseModel):
    error: ErrorDetail
