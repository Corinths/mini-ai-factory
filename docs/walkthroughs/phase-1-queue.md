# Phase 1 walkthrough: batching as parallel slots, and the fair queue

How the model's batch size is set and measured, how the gateway's queue
decides who goes next, what you see when it is working, and how to run the
experiment on your laptop. The decisions and their tradeoffs are in
[ADR-006](../adr/006-batching-as-parallel-slots-and-a-fair-queue.md); this
document is the "how does it actually work" companion. It builds on the
[load test walkthrough](phase-1-loadtest.md), whose test does the measuring.

Status as of 2026-12-10: Phase 1 build-order step 7 is built and was checked
against a stand-in model server (see "What was checked"). The experiment's
real result, Ollama at 1, 2 and 4 slots, comes from your laptop (step 3 below).
With this, every Phase 1 step is built; what is left is the laptop runs.

## What exists now

```
services/gateway/src/gateway/
├── admission.py   the queue: slots, per-tenant lines, turns            (new)
├── main.py        + takes a slot before calling the model, gives it back
├── telemetry.py   + queue depth, wait time, rejections
├── config.py      + GATEWAY_UPSTREAM_MAX_CONCURRENCY, _QUEUE_MAX_DEPTH, _QUEUE_TIMEOUT_SECONDS
└── budget.py      + queue rejections are charged nothing
services/gateway/tests/test_admission.py                               (new)
infra/docker-compose.yml   + OLLAMA_NUM_PARALLEL on ollama, the same number on the gateway
infra/grafana/dashboards/gateway.json   + queue depth, wait and rejection panels
loadtest/chat.js           + RUN names the results file
loadtest/chart.py          + several runs on one chart
Makefile                   + make chart RUNS=... CHART=...
```

## Where the batching happens

The roadmap's step 7 says: collect requests for a few milliseconds, send them
as one batch. In this stack that batch is not built by the gateway. It is
built inside Ollama:

```
                        gateway                          Ollama
requests ──► [ fair queue: waits here ] ──► [ slot 1 ] ─┐
                                        ──► [ slot 2 ] ─┼─► one pass of the model
                                                        │   per generated token,
                                          (N slots)    ─┘   for every slot at once
```

Ollama runs up to `OLLAMA_NUM_PARALLEL` requests at once. Each step of
generation reads the model's weights from memory once and produces the next
token for every running request. Reading the weights is most of the cost of a
step on a laptop, so two requests together take a little longer per step than
one alone, but much less than twice as long. That is the batching gain: more
tokens per second in total, a little slower for each request. The setting is
the batch size, and the experiment measures what it does to p99.

A request that finishes leaves its slot, and the next one joins at the next
step, without waiting for a group to form. So a time window in the gateway
would add its few milliseconds and change nothing else (ADR-006, Context).

## How the queue works

`OLLAMA_NUM_PARALLEL` (default 2) is also the number of requests the gateway
lets through at once: compose sets `GATEWAY_UPSTREAM_MAX_CONCURRENCY` from it.
Requests past that wait in the gateway, not in Ollama. A request goes:

1. Through authentication and the budget check, as before. A request the
   tenant cannot afford gets 429 without waiting.
2. `admission.acquire(tenant)`. If a slot is free, it takes it at once. If
   not, it joins its tenant's line and waits.
3. To the model, holding the slot. For a stream, the slot is held until the
   last chunk, because the model is busy until then.
4. `slot.release()` when the model has stopped: the answer is complete, the
   stream ended, the client hung up, or the upstream failed. Each path calls
   it; a second call does nothing.
5. On release, the slot goes straight to a waiting request, chosen by turns.

### Turns between tenants

Each tenant with requests waiting has a line, oldest first. The tenants take
turns. Say slots are full, tenant A has three requests waiting and B one, in
this arrival order: a1, b1, a2, a3. Freed slots go to:

```
turn:     A      B      A      A
gets:     a1     b1     a2     a3
```

With arrival order instead (what Ollama does), b1 would go second here too,
but if A had sent 50 before b1 arrived, b1 would wait for all 50. With turns
it waits for one of A's. `test_admission.py` checks exactly this order.

### When the queue says no

| Situation | Answer | `error.code` | Charged |
|---|---|---|---|
| 100 requests already waiting (`GATEWAY_QUEUE_MAX_DEPTH`) | 503, `Retry-After: 1` | `queue_full` | nothing |
| Waited 60 s (`GATEWAY_QUEUE_TIMEOUT_SECONDS`) | 503, `Retry-After: 1` | `queue_timeout` | nothing |
| Client hung up while waiting | no answer; it leaves its line | | nothing |

The body is OpenAI's error shape with type `server_error`, which the OpenAI
SDKs retry with backoff. 503, not 429: the budget's 429 means "you used your
share"; this means "the server is busy for everyone".

## Seeing it in Grafana

Three panels show the queue (dashboard "Gateway: inference latency and
throughput"):

- **Requests waiting for a model slot, by tenant**: the queue depth. Flat at
  zero while the model keeps up. It rises before latency does, so it is the
  first sign of overload.
- **Time waiting for a model slot**: p50 and p99 of the wait. Compare with
  "Model call duration": the call duration includes the wait, so the
  difference is time at the model.
- **Queue rejections per second, by tenant**: `queue_full` and
  `queue_timeout`. Should be zero; if not, the model is overloaded for
  minutes, not seconds.

In a trace, the call's span carries `gateway.queue.wait` in seconds, so one
slow request shows whether it waited or generated slowly.

Prometheus names, for your own queries: `gateway_queue_waiting`,
`gateway_queue_wait_duration_seconds_bucket`, `gateway_queue_rejections_total`
(label `gateway_queue_rejection_reason`), each with `gateway_tenant_id`.

## Run it on your laptop

The stack, the model and the `loadtest` tenant from the
[load test walkthrough](phase-1-loadtest.md) are assumed; `MAF_KEY` holds its
key.

### 1. See the queue work

With the stack up (`make up`), open the dashboard at http://localhost:3000.
The `loadtest` tenant can be the flood: run `make loadtest RATES=4
STEP_DURATION=60s RUN=flood`. While it runs, send single requests one after
another as a second tenant (the `demo` tenant from the
[budgets walkthrough](phase-1-budgets.md), or a new one made the same way).
The waiting panel should show `loadtest` waiting and the other tenant near
zero, and the other tenant's answers should stay close to their usual time.

### 2. One run per batch size

Each run restarts Ollama with a different number of slots (the gateway follows
automatically), then runs the default test under its own name. About 7.5
minutes each:

```bash
make up OLLAMA_NUM_PARALLEL=1
make loadtest RUN=parallel-1
make up OLLAMA_NUM_PARALLEL=2
make loadtest RUN=parallel-2
make up OLLAMA_NUM_PARALLEL=4
make loadtest RUN=parallel-4
```

`make up` with a new value recreates the `ollama` and `gateway` containers;
the model stays in its volume. Its first request after a restart loads the
model into memory, so send one request (`curl` from the gateway walkthrough)
before each test, or the first step's p99 includes the load.

### 3. The comparison chart

```bash
make chart RUNS="parallel-1 parallel-2 parallel-4" CHART=ollama-parallel
```

This writes `docs/images/ollama-parallel.png`: each run in its own colour,
p50 solid, p99 dashed, time to first token dotted, and completed against
offered requests per second on the right. Run it while the stack is still up:
time to first token comes from Prometheus.

What to look for:

- **Right panel:** where each run's line leaves the diagonal is its capacity.
  More slots should move it right, until the CPU is used up.
- **Left panel:** at the same tokens per second, more slots usually means
  higher p50 (each request shares the model) but a later, gentler climb in
  p99 (fewer requests waiting). That bend is the trade the roadmap asked to
  see.
- If 4 slots is no better than 2, the CPU or memory bandwidth was already
  used up at 2; the extra slots only share it more thinly.

Then pick the default: the setting with the most throughput whose p99 you
would accept, and change `${OLLAMA_NUM_PARALLEL:-2}` in
`infra/docker-compose.yml` if it is not 2. Commit the chart with a line in the
README on what it shows.

### 4. Check these, which could not be checked without a real model

- Ollama's real throughput at 1, 2 and 4 slots (the experiment itself).
- How the three queue panels look in a browser.
- That the memory Ollama uses grows with slots as expected, and stays well
  within the laptop's (`docker stats ollama` during a run).

## Settings

| Variable | Default | What it does |
|---|---|---|
| `OLLAMA_NUM_PARALLEL` | 2 (compose) | Ollama's slots, and the gateway's limit in compose |
| `GATEWAY_UPSTREAM_MAX_CONCURRENCY` | 0, off (`make run`); compose sets it | Requests at the model at once |
| `GATEWAY_QUEUE_MAX_DEPTH` | 100 | Requests allowed to wait |
| `GATEWAY_QUEUE_TIMEOUT_SECONDS` | 60 | Longest wait before 503 |
| `RUN` (load test) | `summary` | Name of the results file |
| `RUNS`, `CHART` (`make chart`) | `summary`, `latency-throughput` | Which runs to draw, and the PNG's name |

## What was checked, and what was not

Checked on the local stack with the stand-in model server (the gateway image
built from this branch; the stand-in runs as many requests at once as
`OLLAMA_NUM_PARALLEL`, slows each token by about a third for each extra
request running, and queues the rest in arrival order, as Ollama does):

- 13 new tests in `test_admission.py`, all 150 tests passing.
- Fairness, with tenant `loadtest` flooding at 4 requests a second for 40 s
  while `dev` sent six requests one after another, two slots:

  | | `dev`'s six requests | flood p50 | flood p99 |
  |---|---|---|---|
  | Queue on | 2.6, 3.2, 2.2, 3.0, 2.4, 2.5 s | 19.1 s | 32.7 s |
  | Queue off | 26.1, 23.5, 1.1, 0.8, 1.1, 1.0 s | 16.5 s | 31.5 s |

  With the queue off, `dev`'s first requests waited behind the flood in the
  stand-in's queue. The flood's own times barely changed: the queue moves the
  waiting onto the tenant causing it.
- The 1, 2, 4 comparison with short steps (1, 2, 4 requests a second, 20 s
  each), drawn as one chart. One slot completed at most 1.45 requests a
  second; two and four completed 2.0 at 2 offered and about 2.4 at 4. These
  come from the stand-in's made-up timings and say nothing about Ollama; they
  show the runs, the naming and the comparison chart work.
- The queue metrics in Prometheus, and the three panels returning data
  through Grafana's API.

Not checked: everything in step 4 above.

## Security notes

- The queue bounds what overload can cost the gateway: at most 100 requests
  waiting, each for at most 60 s, instead of connections and memory growing
  for as long as a client keeps sending. Requests past that get a quick 503.
- A tenant can still fill the queue for everyone (the depth limit is global).
  Turns keep other tenants' waits short once they are in; a per-tenant depth
  limit is the fix if it matters (ADR-006 §4).
- Queue metrics and the span attribute carry tenant ids and times only, no
  prompt or key text, as with all telemetry (ADR-003).

## Next

Phase 1's steps are all built. What remains is on your laptop: the checks
listed in each walkthrough, the baseline chart for the README
([load test walkthrough](phase-1-loadtest.md), step 4) and the comparison
above. Phase 2 (`docs/ROADMAP.md`) is the network ops MCP server.
