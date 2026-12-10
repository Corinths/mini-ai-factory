# ADR-006: Batching as Ollama's parallel slots, with a fair queue in the gateway

- Status: Accepted
- Date: 2026-12-10
- Authorship: written by Claude. Connor delegated the writing of the project's
  ADRs on 2026-12-10 ("Finish the decision notes for me using best judgement
  and current practices", and, by voice the same day, asked that the docs
  "give the why behind it and make details about why we made those
  decisions") instead of writing them himself, as `CLAUDE.md` otherwise asks.
  The direction is his: offered three ways to do step 7, he picked "Tune plus
  queue" on 2026-12-10. Accepted when its PR merged, on his instruction the
  same day to "keep building and merging". Connor reviews it after the fact
  and can supersede any part of it with a new ADR.
- Code: `services/gateway/src/gateway/admission.py`, `main.py` (the route and
  `stream_completion`), `telemetry.py` (the queue instruments), `config.py`,
  `budget.py` (queue rejections charged nothing), `infra/docker-compose.yml`
  (`OLLAMA_NUM_PARALLEL`), `loadtest/chat.js` and `loadtest/chart.py` (named
  runs, compared on one chart), `infra/grafana/dashboards/gateway.json`
- Walkthrough: `docs/walkthroughs/phase-1-queue.md`

## Context

Phase 1 step 7 (`docs/ROADMAP.md`): "Request batching. Collect requests for a
few milliseconds, then send them as one batch. Measure what batch size does to
p99 at fixed throughput."

The idea behind it is right: a model reads all of its weights from memory for
every token it generates, whether it is generating for one request or for
eight. Generating for several requests in the same pass shares that cost, so
total tokens per second goes up, while each request gets its next token a
little later than it would alone. That is the throughput/latency trade the
roadmap wants to see.

The literal design, a time window in the gateway, does not fit this stack:

- The OpenAI chat completions API takes one conversation per request. There
  is no endpoint to send eight chats as one call and get eight answers back.
  (OpenAI's Batch API is something else: files of requests processed within
  24 hours.) Ollama has no batch endpoint either.
- The batching already happens inside the model server, at a finer grain than
  a time window can. Ollama runs up to `OLLAMA_NUM_PARALLEL` requests per
  model together: each step of generation produces the next token for every
  running request in one pass. A request that finishes frees its slot, and
  the next one joins at the next step, without waiting for the others. vLLM
  does the same with more control ("continuous batching"). A gateway that
  held requests back for a few milliseconds would only add those
  milliseconds: the server would still run them in its own slots.

So the batch size is a setting of the model server, not something the gateway
builds. Connor was offered three ways forward: tune Ollama's parallelism and
add a queue in the gateway (this ADR), move to vLLM for real batching control
(a bigger change, and a heavier container on a laptop), or build the literal
time window as an experiment that shows why it does not help. He picked the
first.

What the gateway can usefully add is control over the requests waiting for a
slot. Ollama queues them itself, in arrival order, and does not report how
many are waiting. With one tenant flooding the server, everyone else waits
behind the whole flood.

## Decision

1. The batch size is `OLLAMA_NUM_PARALLEL`, set explicitly in the compose file
   (default 2), and its effect is measured with the load test at 1, 2 and 4.
2. The gateway admits at most as many requests to the model as Ollama has
   slots. The rest wait in the gateway's queue.
3. The queue takes turns between tenants (round robin), not arrival order.
4. The queue is bounded, in length and in waiting time. A request over either
   limit gets 503 with `Retry-After: 1` and is charged nothing.
5. Waiting is measured: how many wait, how long, how many are turned away.
   Call duration and time to first token include the wait.
6. The queue lives in the gateway process. It is off when its limit is 0,
   which is the default outside the compose stack.

## 1. The batch size is Ollama's parallel slots

### How it works

`infra/docker-compose.yml` sets `OLLAMA_NUM_PARALLEL` on the `ollama` service
from the shell, default 2. `make up OLLAMA_NUM_PARALLEL=4` restarts Ollama with
four slots (Make passes the setting into the environment of `docker compose`,
which substitutes it). The load test names each run (`RUN=parallel-4`), and
`make chart RUNS="parallel-1 parallel-2 parallel-4"` draws the runs as one
chart, one colour per run.

### Why

- This is the knob that actually changes how many requests the model works on
  together, so it is the one whose effect on p99 the roadmap asks to measure.
- Set explicitly, because Ollama's own default depends on the backend: 1 for
  the CPU backend the Docker container uses, a memory-based value for MLX on
  Apple silicon. Without a fixed value, two runs on two machines, or before
  and after an Ollama upgrade, would not be comparable.
- 2 as the default: on the laptop's CPU, a second request costs little extra
  time per step, so throughput rises. More than that is what the comparison is
  for, not something to assume.
- 1, 2 and 4 as the comparison: enough to see the curve bend (one slot is
  plain first come, first served; four is where a laptop CPU is likely past
  its gain), at about 7.5 minutes per run with the load test's default steps.

### Costs

- Each slot reserves room for its own context. Ollama's FAQ: a 2K context with
  4 parallel requests becomes an 8K context and needs the memory for it. On a
  laptop with a small model this is small; with a 7B model and long contexts
  it is not.
- More slots make each answer slower, even when nothing waits: the trade the
  experiment shows. Past the point where the CPU or memory bandwidth is used
  up, they add no throughput and only latency.

### Alternatives

- A time window in the gateway (the roadmap's wording). See Context: no batch
  endpoint to send it to, and the server batches anyway. Rejected.
- vLLM. Real control over batch size and scheduling, and its own metrics for
  waiting and running requests. On a laptop without an NVIDIA GPU it runs on
  CPU only, slowly, and its image is several GB. A good Phase 4 experiment,
  where a GPU is assumed.
- Leaving `OLLAMA_NUM_PARALLEL` unset. Simpler, but the setting would change
  under the test without anyone noticing.

## 2. The gateway admits as many requests as Ollama has slots

### How it works

`GATEWAY_UPSTREAM_MAX_CONCURRENCY` is the number of requests the gateway lets
through to the model at once. Compose sets it from the same
`OLLAMA_NUM_PARALLEL`, so the two always match. A request takes a slot
(`AdmissionQueue.acquire`) after authentication and the budget reservation,
and gives it back (`Slot.release`) when the model has stopped working on it:
when a non-streamed answer has arrived, when a stream ends, when the client
hangs up mid-stream, or when the upstream fails. `release` can be called more
than once, so each of those paths calls it without checking the others.

### Why

- If the gateway admitted more than the slots, the extra requests would wait
  in Ollama's queue, where the gateway cannot see or order them. If it
  admitted fewer, a slot would sit idle while requests wait. Equal is the one
  setting where every waiting request waits in the gateway's queue and the
  model is never idle while work is waiting.
- After the budget check, so a request a tenant cannot afford is refused at
  once instead of waiting for a slot first.
- The slot is held for the whole stream, because the model is busy for the
  whole stream. Releasing it at the first token would let a second request in
  while the first is still generating.

### Costs

- The two numbers must match. Compose ties them together; someone running the
  gateway against another server sets it by hand. Too high is safe (requests
  wait in the server's queue instead, unfairly); too low wastes the model.
- A client that reads a stream slowly holds a slot for as long as it reads.
  On a laptop with one user this does not matter; on a shared deployment, a
  limit on stream duration would.

### Alternatives

- Queueing only, with no slot limit: the queue would never fill, since
  everything goes straight to Ollama. Not useful.
- A semaphore (`asyncio.Semaphore`). It limits concurrency but wakes waiters in
  arrival order, which is the unfairness this queue exists to fix (§3).

## 3. Round robin between tenants

### How it works

Each tenant waiting for a slot has its own line (`deque`), oldest request
first. A rotation (`_turns`) lists tenants with someone waiting. When a slot
is released, `_hand_on` gives it to the oldest request of the next tenant in
the rotation, and moves that tenant to the back if it still has requests
waiting. The slot passes straight from the finished request to the next one,
so a request arriving at that moment cannot take it first. With API keys off,
every request is in one line: plain first come, first served.

### Why

- A tenant sending 50 requests at once should slow itself down, not everyone
  else. With round robin, a tenant sending one request at a time waits for at
  most one request of each other waiting tenant, not for all of their queue.
  On the test stack (walkthrough, "What was checked"), with another tenant
  flooding at 4 requests a second, a light tenant's requests took 2.2 to 3.2
  s through the queue, against 23 to 26 s for its first requests without it.
  The flooding tenant's own latency was about the same either way: fairness
  moved the wait to the tenant causing it.
- Per tenant, not per key: budgets are per tenant (ADR-004), and a tenant
  with two keys is still one customer.
- Round robin by request is the simplest fair rule, and easy to check in a
  test: the order slots are handed out is predictable.

### Costs

- Fair by number of requests, not by amount of work. A tenant whose requests
  ask for 4,000 tokens each gets as many turns as one asking for 50, so it
  gets more of the model's time. Token budgets bound that over time, not
  within the queue.
- No priorities or weights. Every tenant gets the same share of turns.

### Alternatives

- Weighted fair queueing by tokens (deficit round robin, with each request's
  cost estimated from `max_tokens` as the budget does). Fairer by work, more
  code, and harder to explain in a test. Worth it when tenants' requests
  differ much in size.
- Priority classes (interactive before batch). Needs a way for tenants to say
  which they are. Not needed yet.

## 4. A bounded queue, 503 when full or too slow, charged nothing

### How it works

`GATEWAY_QUEUE_MAX_DEPTH` (100) is the most requests allowed to wait at once,
across tenants. One more gets 503 at once, with code `queue_full`.
`GATEWAY_QUEUE_TIMEOUT_SECONDS` (60) is the longest a request waits. Then it
gets 503 with code `queue_timeout`. Both answers carry `Retry-After: 1` and an
OpenAI-shaped error body with type `server_error`. The route treats them like
any other error before the model was called: the budget reservation is
refunded in full (`budget.py`, `_NOTHING_GENERATED`). A client that hangs up
while waiting leaves its line; nothing reaches the model.

### Why

- An unbounded queue turns overload into unbounded latency and memory: every
  waiting request holds a connection and a coroutine. A bound means overload
  shows up as quick, explicit errors.
- 503 is what OpenAI returns when its servers are overloaded, and the OpenAI
  SDKs retry 503 with backoff by default (twice, in the Python SDK). 429 would
  read as "you exceeded your limit", which is what the budget's 429 means and
  is not the case here.
- `Retry-After: 1`: requests finish every few seconds on a laptop model, so a
  second is a reasonable first retry. The SDKs back off further on their own.
- 100 and 60 s: generous on a laptop, where a request takes a few seconds and
  the load test's hardest step offers 4 per second. Ollama's own queue holds
  512, so the gateway's limit is the one that applies.
- Charged nothing: the request never reached the model. Charging the estimate
  would make an overloaded server also eat tenants' budgets.

### Costs

- Retries add load exactly when the server is overloaded. `Retry-After` and
  the SDKs' backoff spread them out; they do not remove them.
- One global depth limit, not per tenant: a flooding tenant can fill the
  queue and make others' new requests get `queue_full`. Round robin keeps
  others' waits short but not their admission. A per-tenant depth limit is the
  fix if this shows up.

### Alternatives

- 429. Wrong meaning (above), and clients may then wait for a rate-limit
  reset that never comes.
- Shedding by age (drop the oldest waiter when full). Kinder to new requests,
  but the oldest one has already waited longest; it is a harder rule to
  explain.

## 5. Waiting is measured

### How it works

Three instruments in `telemetry.py`, all with the tenant id:

| Instrument | Kind | In Prometheus |
|---|---|---|
| `gateway.queue.waiting` | up-down counter: +1 on entering the queue, −1 on leaving it, so its value is the depth | `gateway_queue_waiting` |
| `gateway.queue.wait.duration` | histogram, seconds, the duration buckets | `gateway_queue_wait_duration_seconds_bucket` |
| `gateway.queue.rejections` | counter, with `gateway.queue.rejection_reason` (`queue_full`, `queue_timeout`) | `gateway_queue_rejections_total` |

Each call's span gets `gateway.queue.wait` (seconds). The call's clock starts
before the wait, so `gen_ai.client.operation.duration` and time to first
chunk include it. The dashboard's "Requests waiting for a model slot" panel
plots the queue depth by tenant, and two new panels show the wait's p50 and p99 and
rejections per second.

### Why

- Queue depth was listed as "not yet" in ADR-003 for want of a queue the
  gateway owns. It is the earliest sign of overload: depth rises before
  latency does.
- Including the wait in duration and TTFT: those are what the client
  experiences, and the load test's chart compares them with the client's own
  numbers. The span attribute and the wait histogram split out how much was
  waiting, so a slow request can be blamed on the queue or the model.
- `gateway.*` names: the GenAI conventions have no queue metrics; custom
  metrics belong under the project's own prefix (ADR-003 §4).

### Costs

- A change in meaning: before this slice, duration and TTFT were model time
  only (plus Ollama's hidden queue). With the queue on, a number from before
  and one from after are comparable only when nothing waits.
- One more label value series per tenant per instrument. Tenants are few.

## 6. In the gateway process, off by default outside compose

### How it works

The queue is a plain object in the gateway process, created at startup from
the settings. Everything runs on one asyncio event loop, so there are no
locks: no other code runs between two lines unless one of them awaits.
`GATEWAY_UPSTREAM_MAX_CONCURRENCY=0` (the default in `config.py` and
`.env.example`) turns it off: `acquire` returns at once, as before this slice.
`make up` turns it on; `make run` (the gateway against an Ollama on the
laptop) leaves it off unless set.

### Why

- One gateway process talks to one model server in Phase 1. A queue in memory
  is exact, has no network round trip, and fails with the process it serves.
- Off by default outside compose, because the right value depends on the
  server behind the gateway, which only the person running it knows.

### Costs

- Two gateway replicas (Phase 4) would each admit the full number of slots,
  so the model would get twice as many requests as it has slots. The fix then
  is a share per replica (slots ÷ replicas) or a shared count in Redis, the
  same choice ADR-004 made for budgets. The roadmap's "Redis vs in-process
  limiter" tradeoff is this one.
- Waiting requests are lost when the gateway restarts. Clients see a dropped
  connection and retry.

### Alternatives

- In Redis now. Needed only with more than one gateway, and adds a round trip
  and a failure mode to every request.
- In front of the gateway (a proxy such as Envoy with a concurrency limit).
  Would not know tenants, so could not be fair between them.

## What was checked, and what was not

On the local stack, with the stand-in model server (which runs as many
requests at once as `OLLAMA_NUM_PARALLEL`, slows each token as more run, and
queues the rest in arrival order, as Ollama does):

- Unit tests for the queue: turns between tenants, full and timeout answers,
  a client leaving while waiting, the slot handed on when a wait ends at the
  same moment, and the slot released on every way a request ends.
- Fairness: the numbers in §3.
- The comparison at 1, 2 and 4 slots, drawn as one chart. With one slot the
  stand-in completed at most 1.45 requests a second; with two and four, 2.0
  at 2 offered and about 2.4 at 4. These numbers come from the stand-in's
  made-up timings and say nothing about Ollama; they show the comparison
  works.
- The queue metrics in Prometheus and the three panels returning data through
  Grafana's API.

Not checked (needs Connor's laptop): Ollama's real throughput at 1, 2 and 4
slots, which is the experiment's actual result, and how the new panels look.

## Revisit when

- **The laptop comparison is in.** Set the default `OLLAMA_NUM_PARALLEL` to
  the value with the best throughput whose p99 is acceptable, and say why in
  the walkthrough.
- **There is more than one gateway replica** (Phase 4): divide the slots or
  move the count to Redis (§6).
- **The model server becomes vLLM:** its batch size and scheduling settings
  replace `OLLAMA_NUM_PARALLEL`; its own waiting-requests metric can be
  checked against the gateway's.
- **Tenants' requests differ a lot in size:** weight turns by tokens (§3).
- **One tenant fills the queue for others:** add a per-tenant depth limit (§4).
