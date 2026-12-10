# Phase 1 walkthrough: telemetry and the local stack

What was added to the gateway to measure it, how one model call turns into a
trace and a handful of metric samples, what runs in `make up`, and how to
check all of it on your laptop. The decisions and their tradeoffs are in
[ADR-003](../adr/003-telemetry-with-opentelemetry.md); this document is the
"how does it actually work" companion. It builds on the
[gateway walkthrough](phase-1-gateway.md).

Status as of 2026-12-10: Phase 1 build-order steps 4 (OpenTelemetry) and 5
(docker-compose with Prometheus, Tempo and Grafana, one dashboard) are done.
The stack was run end to end in the environment that wrote it, with a fake
model server in place of Ollama (see "What was checked"). Step 6 (API keys
and budgets) followed in [the budgets walkthrough](phase-1-budgets.md); the
stack's gateway now needs a key, which step 1 below creates. Step 8, the k6
load test, is in [the load test walkthrough](phase-1-loadtest.md); step 7,
batching, is next.

## What exists now

```
services/gateway/
├── Dockerfile               two-stage image: uv builds a venv, a slim image runs it
├── src/gateway/
│   ├── telemetry.py         names, instruments, provider setup, ChatCallTelemetry  (new)
│   ├── sse.py               reads a copy of a streamed answer for telemetry         (new)
│   ├── main.py              wires both in; FastAPI's built-in telemetry switched on
│   ├── config.py            + GATEWAY_UPSTREAM_PROVIDER_NAME, OTEL_EXPORTER_OTLP_ENDPOINT
│   └── schemas.py           + model name capped at 256 characters
└── tests/
    ├── conftest.py          in-memory telemetry providers, shared fixtures            (new)
    ├── test_telemetry.py    spans, metrics, failures, disconnects, no prompt text     (new)
    └── test_sse.py          the stream parser                                           (new)

infra/
├── docker-compose.yml       ollama, model-pull, gateway, otel-collector, prometheus, tempo, grafana
├── otel-collector/config.yaml
├── prometheus/prometheus.yml
├── tempo/tempo.yaml
└── grafana/
    ├── provisioning/        data sources and dashboard loader, read at Grafana startup
    └── dashboards/gateway.json
```

New `make` targets: `up`, `down`, `logs`, `clean-data` (see the Makefile).

## Three words first

- **Span:** one timed piece of work, with a name, a start, an end, a parent,
  and attributes (key/value facts). A **trace** is a tree of spans that share
  a trace id: everything that happened for one request.
- **Metric:** a number recorded many times and summarised. A **counter** only
  goes up (total tokens). A **histogram** counts how many values fell in each
  bucket (how many calls took 0.5 to 1 s, 1 to 2.5 s...), which is what lets
  Prometheus estimate p50 and p99.
- **Provider:** the OpenTelemetry object that decides what happens to spans
  and metrics (keep them in memory, batch and export them, or drop them).
  Code records through the global provider; whoever starts the process
  decides which provider that is.

## At startup

`main.lifespan` calls `configure_telemetry(settings)` (`telemetry.py`) before
creating the upstream client.

1. If `OTEL_EXPORTER_OTLP_ENDPOINT` is not set, it returns a do-nothing
   shutdown function. Nothing else happens; the tracer and meter that
   `telemetry.py` created at import stay no-op proxies, so every
   `record(...)` call costs almost nothing. This is the `make run` case.
2. If it is set, it builds a **Resource** (`service.name=gateway` plus its
   version, merged with `OTEL_RESOURCE_ATTRIBUTES`), a `TracerProvider` that
   batches spans and sends them over OTLP/HTTP, and a `MeterProvider` that
   pushes metrics every `OTEL_METRIC_EXPORT_INTERVAL` ms. It installs both as
   the globals. From that moment the proxies forward to them.
3. `build_upstream_client` instruments the shared `httpx.AsyncClient`, so each
   call to the model server gets its own CLIENT span and a `traceparent`
   header.
4. On shutdown, the `finally` closes the upstream client and then calls the
   returned function, which flushes whatever spans and metrics are still
   buffered.

FastAPI's own telemetry (`FastAPI(telemetry={...})` near the bottom of
`main.py`) records through the same globals, so it switches on at step 2 too.

## The telemetry of one non-streamed call

Read along in `main.chat_completions` and `main.complete`.

1. **FastAPI** has already opened a SERVER span `POST /v1/chat/completions`
   for the incoming request, then `fastapi.dependencies` while it resolved
   the settings and client, then `fastapi.endpoint` around the route function.
2. **`ChatCallTelemetry(body, provider_name=..., server_address=...,
   server_port=...)`** starts the timer and a CLIENT span named
   `chat qwen2.5:7b`, a child of `fastapi.endpoint`. Its attributes are what
   the request says: operation `chat`, provider, model, and `max_tokens`,
   `temperature`, `top_p` if set. Never the messages.
3. **`with call.activate():`** makes that span current while the gateway
   sends the request, so the httpx span (`POST`) becomes its child.
4. **On failure** (timeout, connection refused, 4xx/5xx from the model, an
   answer that does not parse) the matching `call.end(error_type=...)` runs
   before the error response is returned. `error_type` is the same short code
   the client sees in the error body.
5. **On success** `call.record_completion(completion)` copies the response
   model, id, finish reasons and token usage onto the span, and `call.end()`
   records the samples:
   - `gen_ai.client.inference.duration`: one value, seconds since step 2;
   - `...operation.input_tokens` / `...output_tokens`: one value each;
   - `...usage.input_tokens` / `...output_tokens`: added to the totals;
   then ends the span.
6. If anything unexpected is raised, the `except Exception` in
   `chat_completions` ends the call with the exception's class name and
   re-raises, so no call is left open.

Every metric sample carries the same small set of attributes:
`gen_ai.operation.name`, `gen_ai.provider.name`, `server.address`,
`server.port`, `gateway.stream`, `error.type` on failure, and the model name
only if the model server accepted it (ADR-003 §5 explains why a client must
not be able to invent new metric labels).

## What changes for a streamed call

Read along in `main.stream_completion` and `sse.py`.

- **The bytes are still relayed untouched.** Each read from the model server
  is yielded to the client exactly as it came. A copy is fed to
  `SSEJSONParser.feed()`, which keeps any half-received event in a buffer,
  splits complete events on blank lines, and returns their JSON.
- **`call.record_stream_event(event)`** looks at each parsed event:
  - an event whose delta carries text (or a refusal, reasoning, tool calls)
    is a **chunk**. The first one records `time_to_first_chunk`; each later
    one records `time_per_output_chunk`, the gap since the previous chunk;
  - the opening `{"role": "assistant", "content": ""}` event and the closing
    empty event with `finish_reason` are not chunks (ADR-003 §7);
  - the model name, finish reasons and, if the client set
    `stream_options.include_usage`, token usage are picked up on the way.
- **The relay's outcome starts as `client_disconnected`** and only becomes
  "success" after the last byte. So if the client hangs up, the generator is
  closed, its `finally` closes the upstream and ends the call as a
  disconnect. A timeout or broken connection mid-answer ends it with
  `upstream_timeout` or `upstream_error`.
- **If the parser's buffer passes 1 MiB** without a complete event, it stops
  parsing; the relay is unaffected.

## What a trace looks like

This is a real streamed request through the compose stack, as Tempo stored
it:

```
POST /v1/chat/completions        fastapi   SERVER  route, method, status code
├── fastapi.dependencies         fastapi
└── fastapi.endpoint             fastapi
    └── chat qwen2.5:0.5b        gateway   CLIENT  gen_ai.* request and response facts, token usage
        └── POST                 httpx     CLIENT  the HTTP call to the model server
```

Four spans plus the HTTP call, however long the answer. `/healthz` produces
none.

## The metrics, and what Prometheus calls them

The collector pushes metrics to Prometheus over OTLP, and Prometheus
translates the names: dots become underscores, the unit is appended, and
histograms become `_bucket`, `_sum` and `_count` series. These are the names
to use in queries (checked against Prometheus 3.16 in the running stack):

| OpenTelemetry name | In Prometheus | Dashboard panel |
|---|---|---|
| `gen_ai.client.inference.usage.output_tokens` | `gen_ai_client_inference_usage_output_tokens_total` | Output tokens per second |
| `gen_ai.client.inference.usage.input_tokens` | `gen_ai_client_inference_usage_input_tokens_total` | |
| `gen_ai.client.inference.time_to_first_chunk` | `gen_ai_client_inference_time_to_first_chunk_seconds_bucket` | Time to first chunk p50/p99 |
| `gen_ai.client.inference.time_per_output_chunk` | `gen_ai_client_inference_time_per_output_chunk_seconds_bucket` | Time per output chunk p50/p99 |
| `gen_ai.client.inference.duration` | `gen_ai_client_inference_duration_seconds_bucket` | Model call duration; calls by outcome (`_count`) |
| `gen_ai.client.inference.operation.output_tokens` | `gen_ai_client_inference_operation_output_tokens_bucket` | |
| `http.server.active_requests` (FastAPI) | `http_server_active_requests` | Requests in flight |
| `http.server.request.duration` (FastAPI) | `http_server_request_duration_seconds_bucket` | |
| `http.client.request.duration` (httpx) | `http_client_request_duration_seconds_bucket` | |

Attribute names change the same way: `error.type` is the label
`error_type`, `gateway.stream` is `gateway_stream`. `service.name` becomes
the `job` label (`job="gateway"`).

A p99 query, read from the inside out:

```promql
histogram_quantile(0.99,                          # 4. estimate the 99th percentile
  sum by (le) (                                   # 3. add up all series, per bucket boundary
    rate(                                         # 2. per-second increase over the window
      gen_ai_client_inference_time_to_first_chunk_seconds_bucket[5m]  # 1. cumulative bucket counts
    )))
```

## The stack (`infra/docker-compose.yml`)

| Service | Image | Port on your laptop | Job |
|---|---|---|---|
| `ollama` | `ollama/ollama:0.40.21` | none | Runs the model, CPU only |
| `model-pull` | same | none | Downloads `OLLAMA_MODEL` (default `qwen2.5:0.5b`) into the `ollama-models` volume, then exits |
| `gateway` | built from `services/gateway/Dockerfile` | 8000 | The gateway, with telemetry on |
| `otel-collector` | `otel/opentelemetry-collector-contrib:0.166.0` | none | Receives OTLP; metrics to Prometheus, traces to Tempo |
| `prometheus` | `prom/prometheus:v3.16.0` | 9090 | Stores metrics (7 days) |
| `tempo` | `grafana/tempo:2.10.10` | none | Stores traces (3 days) |
| `grafana` | `grafana/grafana:13.3.3` | 3000 | The dashboard, open read-only without login |

Each config file in `infra/` is commented section by section. The order to
read them in follows the data: `docker-compose.yml`, then
`otel-collector/config.yaml`, then `prometheus/prometheus.yml` and
`tempo/tempo.yaml`, then `grafana/provisioning/` and the dashboard.

The gateway image (`services/gateway/Dockerfile`) is commented line by line.
In short: the first stage installs uv and runs `uv sync --frozen --no-dev
--package gateway` twice (dependencies first, so that layer is reused when
only the code changes); the second stage copies just the resulting virtualenv
onto a clean `python:3.12-slim`, runs as an unprivileged user (uid 10001),
and checks `/healthz` every 10 s. No tests, no dev tools, no uv in the final
image (224 MB).

## Run it on your laptop

These steps need your machine (WSL2 Ubuntu). Nothing here needs `sudo` once
Docker is installed.

### 0. Prerequisites

```bash
docker compose version      # needs Compose v2 (Docker Desktop with WSL integration, or Docker Engine in WSL)
```

If you are running the gateway with `make run` from the earlier walkthrough,
stop it first (Ctrl+C): the compose gateway uses the same port, 8000. An
Ollama installed directly on the laptop can stay running; the compose one
does not publish its port, so they do not clash.

### 1. Start the stack

```bash
make up
# or with the roadmap's 7B model (about 4.7 GB to download):
OLLAMA_MODEL=qwen2.5:7b make up

# Watch the model download, then Ctrl+C:
docker compose -f infra/docker-compose.yml logs -f model-pull

# Everything should be "running" except model-pull, which should be
# "exited (0)" once the download is done:
docker compose -f infra/docker-compose.yml ps -a
```

Since the budgets slice ([ADR-004](../adr/004-tenant-keys-and-token-budgets-in-redis.md)),
the stack's gateway needs an API key. Create a tenant with a budget big
enough not to get in the way, and a key for it (the
[budgets walkthrough](phase-1-budgets.md) explains both):

```bash
make admin ARGS="set-tenant dev --tokens-per-minute 1000000"
make admin ARGS="create-key dev"
export MAF_KEY=maf_...   # paste the key it printed
```

### 2. Send traffic

```bash
# One answer, as JSON:
curl -s http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $MAF_KEY" -H 'content-type: application/json' \
  -d '{"model": "qwen2.5:0.5b", "messages": [{"role": "user", "content": "Say hello in five words"}]}'

# Twenty streamed answers, five at a time, with token counts:
for i in $(seq 1 20); do
  curl -s -o /dev/null http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $MAF_KEY" -H 'content-type: application/json' \
    -d '{"model": "qwen2.5:0.5b", "stream": true, "stream_options": {"include_usage": true},
         "messages": [{"role": "user", "content": "Write two sentences about the sea"}]}' &
  [ $((i % 5)) = 0 ] && wait
done; wait

# A model that does not exist: a 404, counted as upstream_rejected, no model label:
curl -s http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $MAF_KEY" -H 'content-type: application/json' \
  -d '{"model": "no-such-model", "messages": [{"role": "user", "content": "hi"}]}'
```

### 3. Look at it

- **Grafana:** <http://localhost:3000>, Dashboards, folder `mini-ai-factory`,
  "Gateway: inference latency and throughput". Metrics arrive every 15 s, so
  give it half a minute. Click a trace id in "Recent model calls" to see the
  span tree above with real timings.
- **Prometheus:** <http://localhost:9090>, try
  `sum by (error_type, gateway_stream) (gen_ai_client_inference_duration_seconds_count)`.

### 4. Check these, which could not be checked without a real model

```bash
# a) Time to first chunk is real. With qwen2.5:0.5b on a CPU expect well under
#    a second; with 7B, a few seconds. Compare with what you see in curl:
time curl -sN http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $MAF_KEY" -H 'content-type: application/json' \
  -d '{"model": "qwen2.5:0.5b", "stream": true, "messages": [{"role": "user", "content": "Count to 20"}]}' | head -c 300

# b) Ollama's stream shape matches the chunk definition: the first event should
#    be {"role":"assistant","content":"..."}. If Ollama puts the first word in
#    that event, it counts (it has text); if the content is empty, it is skipped.
curl -sN http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $MAF_KEY" -H 'content-type: application/json' \
  -d '{"model": "qwen2.5:0.5b", "stream": true, "messages": [{"role": "user", "content": "hi"}]}' | head -n 3

# c) Streamed token counts arrive with include_usage (the last data event before [DONE]):
curl -sN http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $MAF_KEY" -H 'content-type: application/json' \
  -d '{"model": "qwen2.5:0.5b", "stream": true, "stream_options": {"include_usage": true},
       "messages": [{"role": "user", "content": "hi"}]}' | tail -n 4

# d) No prompt text reaches the telemetry backends. Send a marker, wait, search:
curl -s -o /dev/null http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $MAF_KEY" -H 'content-type: application/json' \
  -d '{"model": "qwen2.5:0.5b", "messages": [{"role": "user", "content": "zebra-canary-7731"}]}'
sleep 20
curl -s 'http://localhost:9090/api/v1/series?match[]={job="gateway"}' | grep -c zebra-canary   # expect 0
```

For (d) in Tempo, open the latest trace in Grafana and check that no
attribute contains the marker.

### 5. Stop

```bash
make down          # containers gone; model, metrics and traces kept
make clean-data    # also delete the volumes (the model downloads again next time)
```

### Telemetry without the stack

`make run` still works with no collector and stays quiet. To send its
telemetry somewhere, set `OTEL_EXPORTER_OTLP_ENDPOINT` (and, for the httpx
metric names, `OTEL_SEMCONV_STABILITY_OPT_IN=http`) in `.env`; see
`.env.example`.

## How the tests work

`tests/conftest.py` installs, once per test session, real SDK providers that
keep everything in memory: spans in an `InMemorySpanExporter`, metrics in an
`InMemoryMetricReader` set to delta temporality, so each read returns only
what was recorded since the previous read. (OpenTelemetry lets a process set
its global providers only once, which is why this is per session, not per
test.) The `telemetry` fixture clears both at the start of each test and
offers `span(name)`, `spans()` and `points(metric_name)`.

The tests then send requests through the app with the same fake model server
as the gateway tests and assert on real spans and metric points:

| Test | Shows |
|---|---|
| `test_non_streamed_call_produces_chat_span_and_metrics` | Span name, kind, parent chain to the SERVER span, attributes, every metric with exactly the expected labels |
| `test_streamed_call_records_chunk_timings_and_tokens` | Bytes unchanged; one TTFT sample, one per-chunk sample per later chunk; role-only and empty events not timed; four spans |
| `test_only_events_with_new_output_count_as_chunks` | The chunk definition, case by case |
| `test_failures_record_error_type_without_client_model_name` | Each failure (timeout, refused, 500, 404; streamed or not) gets its `error.type` and no client-chosen model label |
| `test_unparseable_answer_is_an_upstream_error` | A 200 with a body that is not a completion is a failure |
| `test_client_disconnect_mid_stream_is_recorded` | Closing the stream early ends the call as `client_disconnected` and closes the upstream |
| `test_no_prompt_or_answer_text_in_any_telemetry` | Marker strings from the prompt and the answer appear in no span, event or metric |
| `test_health_checks_are_not_traced` | `/healthz` makes no spans |
| `test_sse.py` | Events split across reads at every byte position, CRLF line endings, comments and `[DONE]`, the 1 MiB cap |

Two of these were checked by breaking the code on purpose: removing the
disconnect handling and removing the model-label guard each made their test
fail.

## What was checked, and what was not

Checked where this was written:

- `make lint` and `make test`: 109 tests pass.
- The gateway image builds (224 MB) and runs as uid 10001 with no dev tools
  in it. (The build there needed the sandbox's proxy certificate added in a
  throwaway copy of the Dockerfile; the committed Dockerfile is unchanged.)
- The full compose stack ran, with a small fake OpenAI-compatible model
  server standing in for Ollama (it streams like Ollama: a role-only event,
  words about 80 ms apart, an empty closing event, usage). Under about 170
  requests: every metric above arrived in Prometheus under the names in the
  table; each dashboard query returned data through Grafana (TTFT p50 0.86 s,
  per-chunk p50 0.08 s, about 7 output tokens/s); traces in Tempo had exactly
  the span tree shown above; requests for unknown models were counted as
  `upstream_rejected` with no model label.
- Against the real Ollama container (0.40.21): a request for a model it does
  not have came back as the gateway's 404 `upstream_rejected`, streamed and
  not.

Not checked, because the environment could not download a model:

- Real answers from Ollama: the timings, its stream's first event, and
  streamed usage. Step 4 above checks each.
- The `model-pull` service completing (it needs to reach Ollama's model
  registry).
- How the dashboard looks in a browser. Every query was run through
  Grafana's API, but no one has looked at the panels' layout yet.

## Next slices (roadmap Phase 1, steps 6 to 8)

1. **Per-tenant API keys and token budgets** in Redis, keys hashed at rest:
   done, see the [budgets walkthrough](phase-1-budgets.md). The gateway does
   not set `include_usage` itself; streams without it are charged an
   estimate (ADR-004 §4).
2. **Batching experiment:** done, see the
   [queue walkthrough](phase-1-queue.md). The gateway's fair queue brought
   the queue-depth metric and panels.
3. **k6 load test,** whose latency/throughput chart is the Phase 1 gate:
   done, see the [load test walkthrough](phase-1-loadtest.md). Its chart
   takes time to first token from the histogram above.
