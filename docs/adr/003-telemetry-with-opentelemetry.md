# ADR-003: Gateway telemetry with OpenTelemetry and the GenAI conventions

- Status: Accepted
- Date: 2026-12-10
- Authorship: written by Claude. Connor delegated the writing of this ADR on
  2026-12-10 ("Finish the decision notes for me using best judgement and
  current practices", and, by voice the same day, asked that the docs "give
  the why behind it and make details about why we made those decisions")
  instead of writing it himself, as `CLAUDE.md` otherwise asks. Accepted when
  its PR (#5) merged, on Connor's instruction the same day to "keep building
  and merging". The decisions match the code merged with it; Connor reviews
  them after the fact and can supersede any of them with a new ADR.
- Code: `services/gateway/src/gateway/` (`telemetry.py`, `sse.py`, `main.py`,
  `config.py`), `services/gateway/tests/` (`conftest.py`, `test_telemetry.py`,
  `test_sse.py`)
- Walkthrough: `docs/walkthroughs/phase-1-telemetry.md`

## Context

Phase 1's gate (`docs/ROADMAP.md`) is a latency and throughput chart produced
from real measurements, and a dashboard showing tokens per second, time to
first token (TTFT) p50 and p99, and requests in flight. ADR-002 made the
gateway the single place every model call passes through, so it is where the
measuring goes.

Constraints:

- **Percentiles, not averages.** The question Phase 1 answers is "how slow is
  it for the unlucky user" (p99), not "how slow on average". That needs
  histograms with sensible bucket boundaries.
- **Prompts are sensitive.** `CLAUDE.md`: never put prompt text or API keys in
  logs or telemetry span attributes. Telemetry backends are usually readable
  by more people than the service itself, and keep data for weeks.
- **The gateway must not get slower or less reliable because of telemetry.**
  A collector that is down must not fail or delay requests. Streaming must
  still relay the upstream's bytes unchanged (ADR-002 §7).
- **Later phases plug into the same pipeline.** The MCP agent (Phase 2), the
  red-team harness (Phase 3) and the console (Phase 5) all need to read or
  add to the same traces and metrics, and Phase 4 moves to Kubernetes.
- **The model server is a black box.** The gateway sees an HTTP request go
  out and bytes come back. It cannot see tokenization or the prefill and
  decode phases inside Ollama.

## Decision

| Area | Choice |
|---|---|
| Standard | OpenTelemetry (traces and metrics), names from the GenAI semantic conventions (`gen_ai.*`), written out in one module |
| What is recorded per model call | One CLIENT span `chat {model}`; histograms of duration, time to first chunk, time per output chunk and tokens per call; counters of total tokens |
| HTTP server side | FastAPI's built-in telemetry (`FastAPI(telemetry=...)`), logs off, its own exporter setup off, `/healthz` excluded |
| HTTP client side | `opentelemetry-instrumentation-httpx` on the one upstream client |
| Export | OTLP over HTTP/protobuf to an OpenTelemetry Collector. Off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set. Batched, in the background |
| Buckets | The conventions' recommended boundaries, plus a 120 s duration bucket |
| Cardinality | Client-chosen model name goes on metrics only if the upstream accepted it; `error.type` is a short fixed list |
| Streaming | Parse a copy of the SSE stream on the side; relay the original bytes; cap the parser's buffer at 1 MiB |
| Content | Never: no prompt, answer or key text in spans, metrics or logs. Enforced by a test |
| Not yet | Cost per request, spans inside the model server (queue depth arrived with ADR-006) |

The sections below explain each choice: how it works, why, what it costs, and
what else was considered.

---

## 1. OpenTelemetry, with the GenAI semantic conventions

### How it works

The gateway uses the OpenTelemetry Python API and SDK. Every name it records
(span name, attribute keys, metric names, units) comes from the GenAI
semantic conventions, checked on 2026-12-10 against
`open-telemetry/semantic-conventions-genai` (`model/gen-ai/metrics.yaml`,
`token-metrics.yaml`, `registry.yaml`). The names are string constants at the
top of `telemetry.py`; no other file spells them.

Metrics:

| Metric | Type | What it answers |
|---|---|---|
| `gen_ai.client.inference.duration` | histogram, s | How long a whole model call took (p50, p99) |
| `gen_ai.client.inference.time_to_first_chunk` | histogram, s | Streamed calls: how long until the user saw anything |
| `gen_ai.client.inference.time_per_output_chunk` | histogram, s | Streamed calls: how fast text arrives once it starts |
| `gen_ai.client.inference.operation.input_tokens` / `.output_tokens` | histogram, `{token}` | How big prompts and answers are, per call |
| `gen_ai.client.inference.usage.input_tokens` / `.output_tokens` | counter, `{token}` | Totals; their rate is tokens per second |

Each carries `gen_ai.operation.name` (`chat`), `gen_ai.provider.name`
(`ollama` by default, `GATEWAY_UPSTREAM_PROVIDER_NAME`), `server.address`,
`server.port`, `gateway.stream`, and on failure `error.type`.

### Why

- **One vendor-neutral standard.** Grafana, Tempo, Prometheus, Splunk
  Observability (the AI Factory's monitoring layer, `docs/PLAN.md`) and every
  major APM vendor accept OpenTelemetry. Switching backends is a collector
  config change, not a code change.
- **Conventions instead of invented names.** Dashboards and vendor AI views
  that understand `gen_ai.*` work without custom mapping. It also means the
  later phases' agent and tool spans (`invoke_agent`, `execute_tool`) fit into
  the same vocabulary.
- **Written out, not imported.** The conventions are still at "Development"
  stability and moved to their own repository in 2026. The constants in the
  Python `opentelemetry-semantic-conventions` package lag behind them (they
  still use the older `gen_ai.client.operation.duration` and
  `gen_ai.client.token.usage`, which the current conventions say not to use
  for inference). One module of string constants is easy to audit and to
  update when the names change.
- **Both a histogram and a counter for tokens.** The conventions define both,
  for different questions. The histogram gives "how many tokens does a typical
  answer have" (percentiles). The counter gives totals and, with `rate()`,
  throughput. Deriving totals from a histogram's sum works too, but the
  counter is what the conventions and most dashboards expect.

### Tradeoffs

- "Development" conventions will change. When they do, names change in
  `telemetry.py` and the dashboard; old data under the old names is not
  migrated. Acceptable for a project with weeks of data, not years.
- `gateway.stream` is a custom attribute. It splits streamed from non-streamed
  calls, which have different latency shapes. Custom names use the `gateway.`
  prefix so they never collide with a future convention.

### Alternatives

- **Prometheus client library directly.** Simplest for metrics, but no
  traces, and ties the code to one backend. Phase 2 and 3 need traces.
- **An LLM observability SDK (OpenLLMetry, Langfuse, and similar).** These
  auto-instrument OpenAI client libraries. The gateway is not an OpenAI
  client library user; it relays raw HTTP, so there is nothing for them to
  hook. They also tend to record prompts by default, which this project must
  not do.

---

## 2. Export to a Collector over OTLP/HTTP, and only when asked

### How it works

`configure_telemetry()` runs in the lifespan hook. If
`OTEL_EXPORTER_OTLP_ENDPOINT` is unset, it does nothing: the tracer and
meter stay no-op proxies and nothing leaves the process. If it is set, it
installs a `TracerProvider` with a `BatchSpanProcessor` and a `MeterProvider`
with a `PeriodicExportingMetricReader`, both exporting OTLP over
HTTP/protobuf. The exporters read the standard `OTEL_EXPORTER_OTLP_*`,
`OTEL_METRIC_EXPORT_INTERVAL` and `OTEL_RESOURCE_ATTRIBUTES` variables. At
shutdown the providers are flushed and closed.

### Why

- **Off by default.** `make run` on a laptop with no collector should not
  print export errors every few seconds, and a developer who did not ask for
  telemetry should not have data leaving the process. Turning it on is one
  variable, which docker-compose sets.
- **A Collector, not straight to Prometheus and Tempo.** The gateway sends one
  stream to one place. The collector decides where metrics and traces go,
  can add or drop attributes, and can fan out to Splunk later. Kubernetes
  (Phase 4) runs the same collector as a DaemonSet or sidecar, so the gateway
  does not change between compose and Kubernetes.
- **HTTP, not gRPC.** Same protocol, same collector. The HTTP exporter has no
  `grpcio` dependency (a large compiled wheel), which keeps the container
  image smaller and avoids build problems on new Python versions.
- **Batched and in the background.** A request never waits on the collector.
  If the collector is down, the span queue fills and new spans are dropped
  (the SDK default queue is 2048 spans); requests are unaffected. Losing some
  telemetry during a collector outage is the right trade for a service whose
  job is serving requests.
- **Standard env vars, not gateway settings.** Anyone who knows OpenTelemetry
  already knows them, and tools (compose, Helm charts, the OpenTelemetry
  Operator) set them. Only the endpoint is also a gateway setting, because it
  decides whether telemetry is on at all and is validated as a URL at
  startup, like every other setting (ADR-002 §4).

### Tradeoffs

- With telemetry off, there is no in-process fallback (no console exporter).
  The tests use in-memory exporters instead (§10).
- Up to one export interval of metrics and the last batch of spans can be
  lost if the process is killed rather than stopped. A clean stop flushes.

### Alternatives

- **Prometheus scraping a `/metrics` endpoint.** The classic pull model,
  and Prometheus would not need the collector for metrics. Rejected because
  traces still need a push path, two paths means two configurations, and
  push via the collector works the same in compose and Kubernetes.
- **OpenTelemetry auto-instrumentation (`opentelemetry-instrument`).**
  Configures everything from env vars with no code. Rejected for now: it
  hides the setup that this project is meant to explain, and it patches
  libraries at import time, which makes test isolation harder.

---

## 3. FastAPI's built-in telemetry for the server side, httpx instrumentation for the client side

### How it works

`FastAPI(telemetry={"logs": False, "auto_configure": False, "exclude":
is_health_check})`. FastAPI then records, through the global providers:

- one SERVER span per request (`POST /v1/chat/completions`, with route,
  method and status code),
- `http.server.request.duration` and `http.server.active_requests` (the
  dashboard's "requests in flight"),
- "operation spans": `fastapi.dependencies` (dependency resolution) and
  `fastapi.endpoint` (the route function).

The gateway's `chat {model}` span starts inside the route function, so it is
a child of `fastapi.endpoint`. The upstream `httpx.AsyncClient` is
instrumented with `HTTPXClientInstrumentor.instrument_client`, which adds a
CLIENT span for the HTTP call under the chat span and sends a `traceparent`
header upstream. One trace therefore reads:

```
POST /v1/chat/completions          (FastAPI, SERVER)
  fastapi.dependencies
  fastapi.endpoint
    chat qwen2.5:7b                (gateway, CLIENT, gen_ai.*)
      POST                         (httpx, CLIENT, the actual HTTP call)
```

### Why

- **Built-in rather than the contrib package.** The first version of this
  slice used `opentelemetry-instrumentation-fastapi`. On a streamed answer it
  added a span for the response's background task, and its middleware can
  add an "http send" span per chunk unless told not to. A long answer would
  turn into thousands of spans. FastAPI's own telemetry produces four spans
  per request regardless of answer length, needs no extra dependency, and is
  maintained with the framework, so it does not break on FastAPI upgrades.
- **`logs: False`.** FastAPI's log records for validation failures include
  the invalid input values. For this API that is the prompt. No log pipeline
  is configured today, but this keeps the rule (`CLAUDE.md`) true if one is
  added.
- **`auto_configure: False`.** FastAPI can build its own OTLP exporters when
  `FASTAPI_OTEL_AUTO_CONFIGURE=true` is set. `configure_telemetry()` is the
  one place exporters are set up; an explicit `False` overrides the variable,
  so a stray setting cannot make everything export twice.
- **Health checks excluded.** Docker and Kubernetes call `/healthz` every few
  seconds. Those calls would bury real requests in Tempo and pull the HTTP
  latency histogram towards "fast".
- **httpx spans and `traceparent`.** The chat span measures the whole call
  including reading a streamed answer; the httpx span shows the HTTP part.
  When the upstream becomes vLLM, which can emit its own OpenTelemetry spans,
  the `traceparent` header makes its spans join the same trace.

### Tradeoffs

- FastAPI's built-in telemetry is new. Its span names (`fastapi.endpoint`)
  are FastAPI's choice and could change between 0.x releases; the tests pin
  the span tree so a change is noticed.
- `traceparent` reveals a trace id to the upstream. Harmless for a local
  model server; worth a look if the upstream is ever a third party.

### Alternatives

- **The contrib FastAPI instrumentation** with `exclude_spans` set: works,
  but adds a dependency to get to where the built-in support already is.
  FastAPI disables its built-in telemetry when it detects the contrib
  middleware, so the two cannot be mixed by accident.
- **Only the gateway's own span, no HTTP-level telemetry.** Loses requests
  that fail before reaching the route (validation errors, 404s) and the
  in-flight gauge.

---

## 4. Histogram buckets

### How it works

All three duration histograms use
`[0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120]` seconds.
Token histograms use powers of four from 1 to 67,108,864. Both are passed as
advisory boundaries on the instruments, so any SDK configuration uses them
without a View.

### Why

A histogram stores counts per bucket, and percentiles are estimated by
interpolating inside a bucket. The boundaries decide how precise p50 and p99
can be.

- **The conventions' boundaries,** for the same reason as the names: any
  dashboard built against the conventions lines up with ours.
- **Plus 120 s.** The conventions stop at 60 s. On a laptop CPU, a long
  answer from a 7B model takes 60 to 120 s, and 120 s is the gateway's
  default upstream timeout. Without the extra bucket every such call lands in
  "above 60 s" and p99 can only be reported as "more than a minute". With it,
  every call that did not time out lands in a finite bucket.
- **Same boundaries for all three durations,** as the conventions recommend,
  so TTFT, per-chunk time and total time can be compared on one chart.

### Tradeoffs

- Time per output chunk on a CPU is typically 50 to 200 ms, which falls in
  only three buckets (0.05, 0.1, 0.25). The p50 is coarse. If decode speed
  becomes a thing to tune (the batching slice), add a View with finer
  boundaries for that one metric.

### Alternatives

- **Exponential (base-2) histograms.** Automatic, high-resolution buckets.
  Prometheus supports them as native histograms, but they still need
  feature flags in parts of the Prometheus and Grafana stack, and the
  explicit buckets are easier to explain. Revisit when native histograms are
  the default everywhere.

---

## 5. Keep metric cardinality bounded

### How it works

The request's `model` field is chosen by the client. It is always on the
span. It goes on metric attributes only when the call succeeded or the
upstream returned a response model, meaning the upstream recognised the
name. `error.type` is one of a short fixed list: `upstream_timeout`,
`upstream_unavailable`, `upstream_error`, `upstream_rejected`,
`client_disconnected`, or the class name of an unexpected exception. The
model name is limited to 256 characters by the request schema.

### Why

Every distinct combination of metric attributes is a separate time series in
Prometheus, kept in memory. Spans are stored individually and cost the same
whatever their attributes; metrics are not. A client sending a random model
name per request would otherwise create a new series each time and could
exhaust Prometheus's memory. That is a denial of service on the monitoring
system, through an API anyone with access can call. Names the upstream
accepted are a short list (the models installed in Ollama), so they are safe.

### Tradeoffs

- A failed call to a mistyped model is counted without its model name. The
  span still has it, so the trace answers "which model was it".

---

## 6. Read the stream on the side; never change it

### How it works

`stream_completion` still relays the upstream's raw bytes (ADR-002 §7). Each
read is also fed to `SSEJSONParser` (`sse.py`), which buffers partial
events, splits complete ones on blank lines (accepting `\n`, `\r\n` and
`\r`), and returns their JSON. `ChatCallTelemetry.record_stream_event` reads
timings, finish reasons, the response model and token usage from them. If
the buffer grows past 1 MiB without a complete event, the parser gives up
and telemetry for that call stops recording chunks; the relay continues.

### Why

- **Unchanged bytes.** The client must get exactly what the model sent.
  Re-serialising parsed events could reorder keys or drop fields a client
  depends on.
- **A real parser, not one event per read.** A TCP read can hold half an
  event or three events. Counting reads as chunks would make the timings
  depend on network buffering.
- **1 MiB cap.** A misbehaving upstream that never sends a blank line would
  otherwise make the parser hold everything in memory. Normal events are a
  few hundred bytes.
- **Defensive reads.** Events are not validated; a malformed one is skipped,
  never raised, because telemetry must not break a stream that the client
  would otherwise have received.

### Tradeoffs

- Every streamed byte is parsed twice (once by the gateway, once by the
  client). For a few kilobytes per answer this is negligible.

---

## 7. What counts as a chunk, and what "first" means

### How it works

An event counts as a chunk only if one of its choices' `delta` carries new,
non-empty output: `content`, `refusal`, reasoning text (`reasoning_content`
or `reasoning`), or `tool_calls`. The timer starts when the gateway has
validated the request and is about to call the upstream. Time to first chunk
is recorded at the first chunk; time per output chunk at each later one,
measured from the previous chunk.

### Why

This is the conventions' definition (`gen_ai.response.time_to_first_chunk`
in the registry): role-only opening events, empty events, usage-only events
and end markers are not chunks. It matters in practice. OpenAI-compatible
servers open a stream with `{"role": "assistant", "content": ""}` and close
it with an empty delta carrying only `finish_reason`. Counting the first
would report a TTFT faster than anything the user saw; counting the last
would add a near-zero "chunk" to every answer.

TTFT here includes prompt processing (prefill) and the network hop to the
model server. From outside the model server that is what the user waits for,
and it is the number the Phase 1 dashboard asks for. The metric is called
"time to first chunk", not "first token", because with some servers one
chunk is several tokens.

---

## 8. Every call ends exactly once, including when the client leaves

### How it works

`ChatCallTelemetry.end()` records the duration and tokens and ends the span.
It is idempotent. Every exit path calls it: success, each upstream failure
(with its `error.type`), an unexpected exception (the route's `except
Exception`, which re-raises), and a client disconnect. For streams, the relay
generator starts with the outcome set to `client_disconnected` and only
clears it after the last byte, so if the generator is closed early
(the client went away) its `finally` ends the call as a disconnect. A
background task handles the case where the client left before the stream
started.

### Why

A call that never ends is a span that never exports and a duration that is
never recorded. The calls most likely to be lost that way (client gave up
waiting) are exactly the slow ones, so losing them would make p99 look
better than it is. Defaulting to "disconnected" rather than catching
cancellation avoids swallowing `CancelledError`, which would break the
server's shutdown.

---

## 9. No content in telemetry

### How it works

Spans and metrics carry counts, timings, model names, status codes and
finish reasons. No message text, no answer text, no API keys. FastAPI's
validation logs are off (§3). The httpx instrumentation does not record
bodies.

### Why

`CLAUDE.md` rules it out, and for good reason: traces are kept for weeks and
are readable by everyone who operates the system, which in a shared AI
factory is a much wider group than the tenant who sent the prompt. The
conventions do define opt-in attributes for message content; this project
does not opt in. If content capture is ever needed for debugging, it belongs
in a separate, access-controlled store with its own retention, not in traces.

### How it is enforced

`test_no_prompt_or_answer_text_in_any_telemetry` sends a prompt and an answer
containing marker strings and fails if any span name, span attribute, event
or metric attribute contains them.

---

## 10. Testing with in-memory exporters

### How it works

`tests/conftest.py` installs SDK providers once per test session, with an
`InMemorySpanExporter` and an `InMemoryMetricReader` (delta temporality, so
each test sees only its own data). The `telemetry` fixture clears them and
gives tests helpers to find spans and metric points.

### Why

OpenTelemetry's global providers can be set only once per process, so the
tests install them once and clear the recorded data between tests instead.
The tests then check real spans and real metric points, not mocks of the
SDK, so they also catch mistakes in names, units, parents and attributes.

---

## Not done yet, on purpose

- **Queue depth.** Done: the batching slice added a queue the gateway owns,
  with depth, wait time and rejections as metrics
  ([ADR-006](006-batching-as-parallel-slots-and-a-fair-queue.md) §5). Before
  it, Ollama queued internally and did not expose the depth.
- **Cost per request.** Needs a price per token per model, which needs the
  budgets slice. Token counters are the input it will use.
- **Spans for tokenize, generate, tool calls** (`docs/ROADMAP.md`). The first
  two happen inside the model server and are invisible from the gateway;
  TTFT and time per chunk are their outside view. vLLM can emit its own
  spans, which will join the trace through `traceparent`. Tool-call spans
  arrive with the MCP agent in Phase 2.
- **Token counts for streams that did not ask for them.** OpenAI-compatible
  servers send usage in a stream only when the client sets
  `stream_options.include_usage`. Without it, streamed calls have timings
  but no token counts. The budgets slice will have to decide whether the
  gateway sets it itself.

## Consequences

- Setting `OTEL_EXPORTER_OTLP_ENDPOINT` turns on traces and metrics; nothing
  else changes for clients.
- New metrics or attributes go in `telemetry.py`, with names from the
  conventions or a `gateway.` prefix, and a test.
- Any attribute whose value a client controls needs a cardinality decision
  before it goes on a metric.
- The dashboard and the k6 load test (next slices) read these metrics.

## How this is checked

| Decision | Checked by |
|---|---|
| Span name, kind, parent and `gen_ai.*` attributes (§1, §3) | `test_non_streamed_call_produces_chat_span_and_metrics` |
| Chunk timings, tokens, four spans per streamed request (§3, §6, §7) | `test_streamed_call_records_chunk_timings_and_tokens` |
| Chunk definition (§7) | `test_only_events_with_new_output_count_as_chunks` |
| Each failure has its `error.type`; unaccepted model names stay off metrics (§5) | `test_failures_record_error_type_without_client_model_name` |
| Disconnects are recorded and the upstream closed (§8) | `test_client_disconnect_mid_stream_is_recorded` |
| No prompt or answer text anywhere (§9) | `test_no_prompt_or_answer_text_in_any_telemetry` |
| Health checks not traced (§3) | `test_health_checks_are_not_traced` |
| SSE parsing across split reads, CRLF, the 1 MiB cap (§6) | `test_sse.py` |
| Telemetry off without an endpoint; bad endpoint stops startup (§2) | `test_config.py` |
| All of the above on every change | `make lint` and `make test` in CI |

Checked by running, not by tests: export through a real collector into
Prometheus and Tempo, and the timings against a real Ollama (see the
walkthrough).

## Revisit when

- **The GenAI conventions change or reach Stable.** Update the constants in
  `telemetry.py` and the dashboard queries together.
- **The batching slice lands.** Queue depth: done (ADR-006). A finer
  per-chunk bucket View: still open, worth adding if the laptop's time per
  chunk sits inside one bucket.
- **The upstream becomes vLLM.** Check that its spans join the trace, and
  whether its first chunk carries text (§7).
- **A log pipeline is added.** Keep FastAPI's logs off or scrub validation
  inputs first.
- **Native histograms are the default** in Prometheus and Grafana. Consider
  exponential buckets.
- **Multi-tenancy arrives.** Tenant id on spans is fine; on metrics, only if
  the number of tenants is bounded.
