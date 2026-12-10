# ADR-002: The gateway is a validating proxy to an OpenAI-compatible upstream

- Status: Proposed. Drafted by Claude at Connor's request on 2026-12-10. The
  working agreement in `CLAUDE.md` says Connor writes ADRs: rewrite the parts
  you would explain differently, then mark this Accepted.
- Date: 2026-12-10
- Code: `services/gateway/src/gateway/` (`main.py`, `schemas.py`, `config.py`)
- Walkthrough: `docs/walkthroughs/phase-1-gateway.md`

## Context

Phase 1 starts with the inference gateway: the one service every later layer
sits behind. The MCP agent (Phase 2) calls the model through it, the red-team
harness (Phase 3) attacks through it, Kubernetes policy (Phase 4) allows
traffic to the model only from it, and the console (Phase 5) reports what it
measured. So the first slice has to settle the gateway's contract and its
shape before features are added to it.

Constraints:

- **The model runs on a laptop CPU.** A quantized 7B model in Ollama answers in
  seconds to tens of seconds. The gateway must not hold up other requests
  while one waits, and must not give up on a slow answer too early.
- **The model server will change.** Ollama is the simplest thing that runs on a
  laptop; vLLM is what an AI factory actually runs (real continuous batching,
  GPU). Swapping one for the other should not mean rewriting the gateway.
- **Security is the point of the project.** The gateway is the trust boundary
  between clients and the model. Whatever it lets through, every later
  defence has to cope with.
- **Prompts are sensitive.** `CLAUDE.md` already rules that prompt text never
  goes into logs or telemetry. Error messages are a third place it can leak.

## Decision

| Area | Choice |
|---|---|
| Client-facing API | OpenAI Chat Completions: `POST /v1/chat/completions`, same field names and error shape |
| Upstream | Any OpenAI-compatible server, by base URL. Default: Ollama's `/v1` endpoint, not its native `/api/chat` |
| Request validation | Pydantic allow-list (`extra="forbid"`); only validated fields are forwarded |
| Response validation | Non-streamed answers parsed as a chat completion before they are returned; extra fields kept |
| Configuration | `GATEWAY_*` environment variables, parsed once at startup by pydantic-settings |
| Upstream client | One `httpx.AsyncClient` per process, opened and closed in FastAPI's lifespan hook, injected as a dependency |
| Errors | OpenAI's `{"error": {...}}` body. 504 upstream timeout, 502 upstream down/broken, upstream 4xx passed through. Messages never quote the prompt or the upstream body |
| Streaming | Server-sent events. Open the upstream stream before responding; relay raw bytes; mid-stream errors in-band; always close the upstream |
| Tests | `httpx.MockTransport` as a fake model server, injected via `app.dependency_overrides` |

The sections below explain how each piece works, what it costs, and what else
was considered.

---

## 1. Speak OpenAI's API to clients

### How it works

The gateway exposes `POST /v1/chat/completions` with OpenAI's request fields
(`model`, `messages`, `temperature`, `max_tokens`, `stream`, ...) and returns
OpenAI's response and error shapes. Any OpenAI client library works by
changing only its base URL to the gateway's.

### Why

It is the de facto standard for LLM APIs. Every client library, every agent
framework, k6 scripts and the MCP SDK's examples already speak it. Inventing a
gateway-specific API would mean writing a client for every caller, and would
make the gateway less believable as a model of an enterprise AI gateway, which
in practice all expose this shape.

### Tradeoffs

- The gateway inherits OpenAI's design choices, including ones it does not
  need. It mitigates this by modelling only the subset it uses (see §3).
- "Compatible" is a moving target as OpenAI adds fields. Each new field is a
  deliberate addition, not something that silently passes through.

### Alternatives

- **A custom, smaller API.** Cleaner, but every client would need an adapter.
- **OpenAI's newer Responses API.** Richer, but few local model servers
  implement it, and the Chat Completions shape is what Ollama and vLLM serve.

---

## 2. Proxy to an OpenAI-compatible upstream, starting with Ollama

### How it works

The gateway forwards to `{GATEWAY_UPSTREAM_BASE_URL}/chat/completions`. The
default base URL is `http://localhost:11434/v1`, Ollama's own
OpenAI-compatible endpoint. The gateway does no format translation: what it
sends upstream is already an OpenAI request, and what comes back is already an
OpenAI response.

### Why

Because Ollama, vLLM, llama.cpp's server and hosted APIs all serve this same
endpoint, the upstream becomes a configuration value. Moving from Ollama to
vLLM (Phase 4 or 5, or a GPU box) is a change to one environment variable.
The gateway's code is then entirely about the things a gateway is for:
validation, limits, telemetry and policy.

### Tradeoffs

- Ollama's OpenAI-compatible endpoint is a compatibility layer over its native
  API and does not expose every Ollama-specific option (such as per-request
  context length). None are needed yet.
- The gateway trusts that the upstream really is OpenAI-compatible. §3's
  response validation turns a mismatch into a clear 502 instead of a confusing
  pass-through.

### Alternatives

- **Ollama's native `/api/chat`, translated to OpenAI format in the gateway.**
  Full access to Ollama options, but the translation code would be thrown away
  when the upstream changes, and streaming formats differ (Ollama's native
  stream is newline-delimited JSON, not SSE).
- **vLLM from the start.** The better batching story (the roadmap's "Ollama vs
  vLLM" ADR), but vLLM is built for GPUs; on a laptop CPU it is slow and
  awkward to install. Deferred, and made cheap to switch to by this decision.

---

## 3. Validate both directions, with an allow-list on requests

### How it works

`schemas.ChatCompletionRequest` declares every accepted field with its type and
range (temperature 0 to 2, at least one message, role one of system, user,
assistant). FastAPI parses the body into it before the route runs. The model
uses `extra="forbid"`, so an unknown field is a 400 naming that field. The
route then forwards `body.model_dump(exclude_none=True)`: the validated
object, re-serialized. The raw request bytes are never forwarded.

Non-streamed responses are parsed into `schemas.ChatCompletionResponse` before
being returned. That model uses `extra="allow"`: it checks the fields the
gateway relies on (`id`, `object`, `model`, `choices`, `usage`) and keeps
anything else the upstream added.

### Why

- **Allow-list over deny-list.** Model servers accept options with real
  effects: `logit_bias` can force or forbid tokens, server-specific options can
  change memory use. A gateway that forwards unknown fields lets any client
  reach every option the upstream has, including ones added after the gateway
  was reviewed. With an allow-list, the gateway's attack surface is exactly the
  fields in `schemas.py`.
- **Reject early.** A malformed request costs nothing to reject here and a
  model call to reject upstream.
- **Typed data for later layers.** Rate limits, token budgets (later Phase 1)
  and guardrails (Phase 3) read `body.messages` as objects, not JSON.
- **Asymmetry on responses is deliberate.** The gateway is strict about what it
  lets in and lenient about what it passes back, because clients may depend on
  extra response fields (`system_fingerprint`, for example) and dropping them
  protects nothing.

### Tradeoffs

- A client library that sends a field the gateway has not modelled gets a 400
  until the field is added. That is friction on purpose; supporting a field is
  a one-line change plus a review of what it does.
- Re-serializing changes formatting (key order, whitespace) of what the
  upstream receives. Nothing depends on it.
- `choices` is typed loosely (`list[dict]`) for now. The gateway does not read
  it yet; Phase 3's output filters will give it a strict model.

---

## 4. Configuration from environment variables via pydantic-settings

### How it works

`config.Settings` declares each setting with a type and default. Values come
from `GATEWAY_`-prefixed environment variables, or from a local `.env` file
when the variable is not set. `get_settings()` builds the object once per
process (`lru_cache`), at startup, from the lifespan hook.

### Why

Twelve-factor style config (environment variables) works unchanged on the
laptop, in docker-compose and in Kubernetes. Declaring settings as typed
fields means a bad value (`GATEWAY_UPSTREAM_TIMEOUT_SECONDS=thirty`, or a
non-URL base URL) stops the process at startup with an error naming the
variable, rather than failing on the first request. The prefix keeps
variables from colliding when services share one `.env` or compose file.

### Tradeoffs

- One more dependency (pydantic-settings, plus python-dotenv for `.env`).
  It is maintained by the Pydantic team and the project already depends on
  Pydantic.
- `lru_cache` makes settings a process-wide singleton. Tests that need other
  values override the dependency or clear the cache.

---

## 5. One shared HTTP client, opened in the lifespan hook, injected as a dependency

### How it works

`lifespan()` creates one `httpx.AsyncClient` when the server starts and closes
it when the server stops. Routes receive it through `Depends(get_upstream)`.

### Why

- **Connection reuse.** An `AsyncClient` keeps a pool of open connections.
  One client per process means consecutive requests reuse a connection instead
  of paying a TCP (and, with a remote upstream, TLS) handshake every time.
  A client created per request discards that pool on every call.
- **Clean shutdown.** Open connections are closed deliberately, not left to
  the garbage collector.
- **Testability.** Because routes ask for the client instead of importing a
  global, a test swaps in a fake with one line (§8) and the route code runs
  unchanged.
- **An explicit timeout.** httpx's default is 5 seconds, which would cut off
  most answers from a CPU model. The default here is 120 seconds, configurable.

### Alternatives

- **A module-level global client.** Simpler, but created at import time
  (before config is read) and harder to replace in tests.
- **`requests`.** Synchronous: every in-flight model call would block the
  event loop, and with it every other request on the worker.

---

## 6. Errors: distinct statuses, OpenAI's shape, no echoed content

### How it works

| What happened | Client sees |
|---|---|
| Request fails validation | 400, `invalid_request_error`, which field and why |
| Upstream did not answer within the timeout | 504, `upstream_timeout` |
| Upstream unreachable (not running, refused, DNS) | 502, `upstream_unavailable` |
| Upstream returned 5xx | 502, `upstream_error` |
| Upstream returned 200 with something that is not a chat completion | 502, `upstream_error` |
| Upstream returned 4xx (e.g. 404 for an unknown model) | same status, `invalid_request_error`, code `upstream_rejected` |

Every error body is OpenAI's `{"error": {"message", "type", "code"}}`. Every
message is written by the gateway.

### Why

- **Distinct statuses are operational signals.** "The model is slow" (504),
  "the model is down" (502) and "the request is wrong" (4xx) need different
  responses from a client and, once telemetry lands, from whoever watches the
  dashboard.
- **OpenAI's shape** means client libraries raise their normal typed
  exceptions for gateway errors.
- **No echoed content.** FastAPI's default validation error includes each
  offending `input` value, which for this API is the prompt. Upstream error
  bodies can quote the request too. Both are replaced by gateway-written
  messages that say where the problem is, never what the content was. This
  extends the existing rule (no prompt text in logs or spans) to error
  responses, which end up in client logs and bug reports. Two tests check it.
- **400, not 422,** because that is what OpenAI returns for an invalid request
  and what clients branch on.

### Tradeoffs

- Hiding the upstream's message makes some failures harder to debug from the
  client side ("rejected with status 400", but why?). Once telemetry lands, the
  reason belongs in the gateway's own logs, with content redacted, not in the
  response.

---

## 7. Streaming with server-sent events

### How it works

With `"stream": true`, the gateway:

1. Opens the upstream stream and reads only the status line and headers
   (`client.send(request, stream=True)`).
2. If the upstream failed or rejected the request, returns the same errors as
   §6, with real HTTP statuses.
3. Otherwise returns a `StreamingResponse` (`text/event-stream`) whose
   generator forwards the upstream's bytes as they arrive (`aiter_raw`).
4. If the upstream fails after the first byte, sends one final SSE event
   holding an OpenAI-style error.
5. Closes the upstream response when the stream ends, errors, or the client
   disconnects.

`stream_options.include_usage` is accepted and forwarded, so the upstream can
end the stream with a token-count chunk.

### Why

- **Streaming is what makes time to first token (TTFT) exist.** Without it the
  user sees nothing until the whole answer is generated. TTFT p50/p99 is a
  Phase 1 metric.
- **Open before responding.** Once a `StreamingResponse` is returned, `200 OK`
  is on the wire and the status cannot change. Checking the upstream first
  means "model server not running" is still a 502, not a 200 with an error
  hidden in the body. Only genuinely mid-answer failures go in-band, which is
  also how OpenAI's own API reports them.
- **Raw relay.** The upstream already emits OpenAI-format chunks. Passing bytes
  through adds almost nothing to latency (measured by hand: the first event
  reached the client about 40 ms after the upstream sent it, against a local
  fake server).
- **Always close the upstream.** Closing the connection is how Ollama learns
  the client is gone and stops generating. Without it, an abandoned request
  keeps consuming CPU, and later GPU time and tenant budget. A `finally` in the
  generator covers completion, errors and disconnects; a background task
  covers a client that disconnects before the generator starts.

### Tradeoffs

- The gateway cannot see the content of a streamed answer while relaying raw
  bytes. Token-level telemetry and Phase 3's output filters will need to parse
  each event instead; the relay function is the place to do it.
- In-band errors are only understood by clients that look for them. OpenAI's
  libraries do.

### Alternatives

- **WebSockets** (an ADR the roadmap lists): bidirectional, which a completion
  does not need, and not what OpenAI clients speak. SSE is plain HTTP, works
  through proxies, and is what every OpenAI-compatible server emits.
- **`async with client.stream(...)`** inside the route: closes the upstream
  response as soon as the route returns, before any byte is relayed.

---

## 8. Testing with a fake model server

### How it works

Tests replace the `get_upstream` dependency with an `httpx.AsyncClient` whose
transport is `httpx.MockTransport(handler)`. The handler is a plain function
that receives the request the gateway sent and returns a canned response, or
raises the exception a real failure would. The gateway itself is called
in-process through `httpx.ASGITransport`.

### Why

Every branch in §6 and §7 runs in milliseconds and deterministically,
including the ones a live model cannot produce on demand (a timeout, a 500, a
garbage body, a connection dropped mid-stream). The handler also records what
the gateway sent, so tests assert that only validated fields left the
gateway. No network, no Ollama, so the tests run in CI as-is.

### Tradeoffs

- Mocks prove the gateway handles the responses they describe, not that real
  Ollama sends those responses. The end-to-end check against a real Ollama is
  manual for now (walkthrough, "Verify it yourself"), and becomes automatic
  when docker-compose and the k6 load test land.

---

## Consequences

- Clients use any OpenAI SDK with `base_url` set to the gateway's `/v1`.
- Adding a request field means adding it to `ChatCompletionRequest`, with a
  test, after checking what it does upstream.
- Switching model servers means changing `GATEWAY_UPSTREAM_BASE_URL`.
- The gateway is now the single place to add auth, budgets, telemetry and
  guardrails. Each later slice adds one of them here.

## Revisit when

- **Per-tenant API keys arrive** (next Phase 1 slices). Add an auth
  dependency, and a gitleaks rule for the key prefix (see ADR-001, "Revisit
  when").
- **Telemetry lands.** Record status, latency, TTFT and token counts per
  request, never content. Streaming will then parse events instead of
  relaying raw bytes.
- **Tool calling arrives** (Phase 2). Add the `tool` role and `tools` field to
  the allow-list, deliberately.
- **The upstream becomes remote or TLS.** Revisit the timeout, add retries for
  idempotent failures (connection refused, not mid-generation), and consider a
  readiness endpoint that checks the upstream.
- **Payload size matters.** Add a request size limit at the gateway so one
  huge prompt cannot tie up the model.
