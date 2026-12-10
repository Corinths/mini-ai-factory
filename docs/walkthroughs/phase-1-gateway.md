# Phase 1 walkthrough: the inference gateway

What was built, how a request moves through it line by line, how to run and
verify it on your laptop, and how the tests work. The decisions and their
tradeoffs are in
[ADR-002](../adr/002-gateway-proxies-openai-compatible-upstream.md); this
document is the "how does it actually work" companion.

Status as of 2026-12-10: Phase 1 build-order steps 2 (OpenAI-compatible
endpoint) and 3 (streaming) are done. Steps 1 (pull a model) and the manual
check below need your machine. Steps 4 and 5 (telemetry, compose) followed
in [the telemetry walkthrough](phase-1-telemetry.md), step 6 (API keys and
budgets) in [the budgets walkthrough](phase-1-budgets.md), step 8 (k6) in
[the load test walkthrough](phase-1-loadtest.md); step 7 (batching) is next. `make run` keeps keys off, so the commands below
need no key.

## What exists now

```
services/gateway/
├── pyproject.toml          runtime deps: fastapi, uvicorn, httpx, pydantic-settings
├── src/gateway/
│   ├── config.py           GATEWAY_* environment variables -> typed Settings
│   ├── schemas.py          request/response models: the trust boundary
│   └── main.py             the app: lifespan, routes, error mapping, streaming
└── tests/
    ├── test_healthz.py
    ├── test_config.py             settings and timeouts (4 tests)
    └── test_chat_completions.py   19 tests against a fake model server
```

Endpoints:

| Method and path | What it does |
|---|---|
| `GET /healthz` | Liveness: the process is up. Checks no dependencies on purpose. |
| `POST /v1/chat/completions` | OpenAI-compatible chat. Validates, forwards to the model server, returns its answer (as JSON, or as server-sent events with `"stream": true`). |
| `GET /docs` | FastAPI's interactive API docs, generated from the code. |

## The life of one request

Follow a non-streamed request from the moment uvicorn receives it. File and
function names are the places to read along.

### 0. At startup (`main.lifespan`)

Before any request, uvicorn runs the lifespan hook once:

1. `get_settings()` (`config.py`) reads `GATEWAY_UPSTREAM_BASE_URL`,
   `GATEWAY_UPSTREAM_TIMEOUT_SECONDS` and
   `GATEWAY_UPSTREAM_CONNECT_TIMEOUT_SECONDS` from the environment (or
   `.env`), checks their types, and caches the result. A bad value stops the server here, with
   the variable's name in the error.
2. `build_upstream_client()` creates the one `httpx.AsyncClient` the process
   will use, with the base URL and timeouts from settings: 5 seconds to open
   a connection, 120 seconds for each read after that (ADR-002 §5 explains
   the split). It holds a pool of
   connections that every request reuses.
3. The client is stored on `app.state.upstream`. On shutdown, the code after
   `yield` closes it.

### 1. FastAPI matches the route and validates the body

A `POST /v1/chat/completions` arrives with a JSON body. Before
`chat_completions()` runs, FastAPI:

- parses the JSON into `ChatCompletionRequest` (`schemas.py`). Every field is
  checked: `messages` must be non-empty, each `role` must be system, user or
  assistant, `temperature` must be 0 to 2, and so on. Any field not declared in
  the model is rejected (`extra="forbid"`).
- if anything fails, raises `RequestValidationError`, which
  `handle_validation_error()` turns into a 400 in OpenAI's error shape. The
  message names the field and the problem, never the value, because the value
  is usually the prompt.
- calls `get_upstream()` to supply the `upstream` argument: the shared client
  from step 0. (In tests, this is where a fake is swapped in.)

So the first line of `chat_completions()` only ever sees a valid request.

### 2. `chat_completions()` builds what goes upstream

```python
payload = body.model_dump(exclude_none=True)
```

This turns the validated object back into a dict. Two consequences:

- Only declared fields can be in it, so a client cannot smuggle an option
  through to the model server.
- `exclude_none=True` drops optional fields the client did not set, so the
  model server applies its own defaults rather than receiving `null`.

If `body.stream` is true, the function hands off to `stream_completion()`
(next section). Otherwise:

### 3. One awaited call to the model server

```python
response = await upstream.post("/chat/completions", json=payload)
```

httpx joins the relative path onto the base URL, so with the default settings
this is `POST http://localhost:11434/v1/chat/completions`, Ollama's
OpenAI-compatible endpoint.

`await` is where the design pays off. The model may take 20 seconds; during
that time this coroutine is suspended and the event loop keeps serving other
requests on the same process. A blocking client would stall all of them.

If the call raises, the exception type decides the error:
`TimeoutException` becomes 504, any other `TransportError` (connection
refused, DNS failure) becomes 502. The timeout check comes first because a
timeout is also a `TransportError`.

### 4. Check the status, then the shape

- Upstream 5xx: 502 (`upstream_status_error()`). The model server broke; not
  the client's fault.
- Upstream 4xx: same status passed through, with a gateway-written message.
  Ollama returns 404 for a model name it does not have, so the client learns
  that, without seeing Ollama's message (which could quote the request).
- 200: the body is parsed as a `ChatCompletionResponse`. If it is not a chat
  completion (an HTML error page from a proxy, a changed API), 502.

### 5. Return the answer

```python
return JSONResponse(content=completion.model_dump(exclude_unset=True))
```

`exclude_unset` returns exactly the fields the upstream sent, including ones
the gateway does not model (`system_fingerprint`), and nothing it did not send.

## Streaming: what changes with `"stream": true`

`stream_completion()` does the same job in two phases, because an HTTP status
can only be sent once, before the body:

1. **Before committing to a status.** `upstream.send(request, stream=True)`
   sends the request and returns as soon as the upstream's status line and
   headers arrive, without reading the body. Timeouts, refused connections,
   4xx and 5xx are handled exactly as above, with real HTTP status codes.
2. **After the upstream says 200.** The function returns a
   `StreamingResponse`. Starlette sends `200 OK` and the
   `text/event-stream` headers, then pulls bytes from the `relay()` generator
   and writes each one to the client as soon as it is yielded.

`relay()` is a loop over `response.aiter_raw()`: whatever bytes arrive from
Ollama are yielded straight on. Ollama already emits OpenAI's SSE format, one
`data: {...}` event per chunk of tokens, ending with `data: [DONE]`, so no
translation is needed.

Two things the generator guarantees:

- **A failure mid-answer becomes a final event**, `data: {"error": {...}}`,
  because the 200 is already on the wire.
- **The upstream connection is always closed** (`finally: await
  response.aclose()`), including when the client hangs up halfway. Starlette
  cancels the generator on disconnect, the `finally` runs, the connection to
  Ollama closes, and Ollama stops generating. Without that, an abandoned
  request keeps the CPU busy for an answer nobody reads.

Ask for token counts on a streamed answer with
`"stream_options": {"include_usage": true}`; the upstream then sends one last
chunk with `usage` before `[DONE]`. Token budgets will depend on this.

## Run it on your laptop

These steps need your machine (WSL2 Ubuntu); they were not run in the
environment that wrote this code. Commands that need `sudo` are printed for
you to run, per `CLAUDE.md`.

### 1. Install Ollama and pull a model

```bash
# Installs Ollama into WSL2 (asks for your sudo password).
curl -fsSL https://ollama.com/install.sh | sh

# If the installer could not start it as a service (no systemd in WSL), run it
# in its own terminal and leave it running:
ollama serve

# The roadmap's model: Qwen 2.5 7B, 4-bit by default, about 4.7 GB.
ollama pull qwen2.5:7b
# Optional: a tiny model for fast checks while developing (about 400 MB).
ollama pull qwen2.5:0.5b
```

Check Ollama itself answers before involving the gateway:

```bash
curl http://localhost:11434/v1/models
```

### 2. Start the gateway

```bash
make run
```

That runs `uv run uvicorn gateway.main:app --reload`, on
`http://127.0.0.1:8000`. `--reload` restarts it when you save a file. With
no `.env`, the defaults point at Ollama on `localhost:11434`; to change them,
`cp .env.example .env` and edit.

### 3. Verify it yourself

Non-streamed:

```bash
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model": "qwen2.5:0.5b", "messages": [{"role": "user", "content": "Say hello in five words"}]}'
```

Expect a JSON body with `choices[0].message.content` and `usage`.

Streamed (`-N` turns off curl's buffering so you see events arrive):

```bash
curl -sN http://127.0.0.1:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model": "qwen2.5:0.5b", "stream": true, "stream_options": {"include_usage": true},
       "messages": [{"role": "user", "content": "Count to ten"}]}'
```

Expect `data: {...}` lines appearing one by one, a usage chunk, then
`data: [DONE]`. If your Ollama version ignores `stream_options`, the usage
chunk is simply missing.

The error paths, each worth seeing once:

```bash
# Unknown field: 400 naming logit_bias, nothing sent to Ollama.
curl -s localhost:8000/v1/chat/completions -H 'content-type: application/json' \
  -d '{"model": "qwen2.5:0.5b", "logit_bias": {}, "messages": [{"role": "user", "content": "hi"}]}'

# Model Ollama does not have: Ollama's 404 passed through.
curl -s localhost:8000/v1/chat/completions -H 'content-type: application/json' \
  -d '{"model": "no-such-model", "messages": [{"role": "user", "content": "hi"}]}'

# Stop Ollama (Ctrl+C in its terminal), then repeat a valid request: 502 upstream_unavailable.
```

With an OpenAI client library, which is the point of the API shape (`uv run
--with openai` uses the library for this one command without adding it to the
project):

```bash
uv run --with openai python -c '
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8000/v1", api_key="not-checked-yet")
r = client.chat.completions.create(model="qwen2.5:0.5b", messages=[{"role": "user", "content": "hi"}])
print(r.choices[0].message.content, r.usage)
'
```

The `api_key` is required by the library but ignored by the gateway until the
per-tenant keys slice.

## How the tests work

`make test` runs the gateway's 24 tests in well under a second, with no Ollama and
no network. The setup is at the top of `tests/test_chat_completions.py`:

- **The fake model server** is `httpx.MockTransport(handler)`. `handler` is a
  plain function: it receives the exact request the gateway sent and returns
  an `httpx.Response`, or raises the exception a real failure would raise
  (`ReadTimeout`, `ConnectError`). No socket is opened.
- **Swapping it in.** The `use_upstream` fixture builds a client on that
  transport and sets `app.dependency_overrides[get_upstream]`, so FastAPI hands
  the route the fake instead of the real client. The fixture clears the
  override after each test.
- **Calling the gateway.** The `client` fixture uses `httpx.ASGITransport`,
  which feeds requests straight into the FastAPI app in-process. Note that it
  does not run the lifespan hook, which is fine here because the dependency
  override replaces the only thing the lifespan creates.
- **Streaming fakes.** `FakeStream` is a response body that yields chunks one
  at a time, can raise partway through, and records whether the gateway closed
  it.

What the tests pin down:

| Behaviour | Test |
|---|---|
| Valid request forwarded with only validated fields, answer returned intact | `test_forwards_validated_request_and_returns_completion` |
| Unknown field, bad role, empty messages, out-of-range value, missing model: 400, upstream never called | `test_invalid_requests_are_rejected_before_any_upstream_call` |
| Validation errors and upstream errors never contain the prompt | `test_validation_errors_do_not_echo_the_prompt`, `test_upstream_error_body_is_not_passed_to_the_client` |
| Timeout, refused, 500, garbage 200, upstream 404 each map to their own error | `test_upstream_failures_map_to_distinct_errors` |
| Streamed events relayed byte for byte; upstream closed at the end | `test_stream_relays_upstream_events_unchanged` |
| Streaming failures before the first byte are real HTTP errors | `test_stream_failures_before_first_byte_are_real_http_errors` |
| Upstream dying mid-stream ends with an error event; upstream closed | `test_stream_failure_mid_answer_is_reported_in_band` |
| Bad setting values stop startup, naming the setting | `test_bad_settings_fail_at_startup` |
| Connect timeout is short and separate from the read timeout | `test_connect_timeout_is_separate_from_read_timeout` |

## What was checked, and what was not

Checked where this was written:

- `make lint` and `make test` pass (19 chat-completion tests, 4 settings tests,
  1 health test).
- The gateway was run under uvicorn against small fake model servers over
  real sockets: a non-streamed request returned the fake's answer through the
  lifespan-created client; a streamed request delivered its first event to
  curl about 40 ms after the fake sent it; and closing curl mid-answer closed
  the gateway's connection to the fake within one chunk.
- A bad `GATEWAY_UPSTREAM_TIMEOUT_SECONDS` stops startup with an error naming
  it (now also a unit test).

Not checked, because it needs your machine:

- Against real Ollama. The fake servers mimic Ollama's documented responses,
  but run "Verify it yourself" once to confirm, especially the 404 for an
  unknown model and `stream_options` support in your Ollama version.

## Next slices (roadmap Phase 1, steps 4 to 8)

1. **Telemetry:** done, see [phase-1-telemetry.md](phase-1-telemetry.md).
2. **docker-compose and `make up`:** done, same walkthrough.
3. **Per-tenant API keys and token budgets:** done, see
   [phase-1-budgets.md](phase-1-budgets.md).
4. **k6 load test**, whose latency/throughput chart is the Phase 1 gate: done,
   see [phase-1-loadtest.md](phase-1-loadtest.md).
5. **Batching experiment**, measured against the load test's baseline.
