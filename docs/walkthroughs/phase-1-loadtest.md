# Phase 1 walkthrough: the k6 load test and the latency/throughput chart

What the load test does, how to read its output and the chart, and how to run
it on your laptop. The decisions and their tradeoffs are in
[ADR-005](../adr/005-load-testing-with-k6.md); this document is the "how does
it actually work" companion. It builds on the
[budgets walkthrough](phase-1-budgets.md), because the test runs as a tenant.

Status as of 2026-12-10: Phase 1 build-order step 8 is built and was run end
to end against a stand-in model server (see "What was checked"). The chart in
the README comes from your laptop (step 5 below). It is built before step 7,
batching, so that batching has a baseline to be measured against.

## What exists now

```
loadtest/
├── chat.js        the k6 script: steps of fixed request rates, per-step metrics   (new)
├── chart.py       summary.json (+ Prometheus) -> the latency/throughput PNG     (new)
└── results/       summary.json from the last run; git-ignored
infra/docker-compose.yml   + k6 service, "loadtest" profile (not started by make up)
Makefile                   + make loadtest, make chart
```

## The question the chart answers

A model server can only work on so much at once. Below that, a request's
latency is just the time the model takes for it. Above it, requests wait for
each other, and latency is model time plus queue time. The queue grows as long
as more arrives than leaves, so latency does not rise gently past that point:
it climbs steeply. The chart finds where.

```
latency
  │                              ╱
  │                            ╱      past the knee: requests queue,
  │                          ╱        latency grows with every step
  │                       ╱
  │ ───────────────────╯             below the knee: the model keeps up,
  │                                   latency is just generation time
  └──────────────────────────────── throughput (tokens/s)
                       ↑ capacity
```

Throughput stops growing at the same point: once the model is busy all the
time, sending more only lengthens the queue.

## How one run works

```
step 1: 0.25 req/s for 60 s │ gap 30 s │ step 2: 0.5 req/s for 60 s │ gap │ ... │ step 5: 4 req/s
```

1. **One step per rate.** For each rate in `RATES`, k6 starts requests on a
   fixed schedule for `STEP_DURATION`. At 0.5 req/s, one request every 2 s,
   whether or not the previous one has answered. That is the open model
   (ADR-005 §2), and it is what lets a queue build when the model falls
   behind. A test that waited for each answer before sending the next would
   slow down with the system and never see the queue.
2. **The gap.** After each step, `STEP_GAP` lets the requests still running
   finish, so the next step starts with an empty queue.
3. **Each request** is a chat completion for one of four short prompts,
   streamed, capped at 128 output tokens, with the load test tenant's key.
   The script reads the whole stream, requires `data: [DONE]` and no error
   event, and takes the token count from the final usage chunk.
4. **What is recorded per step:** latency of successful answers
   (`chat_ok_duration`), output tokens, the failure rate, and how many
   requests were dropped or cut off.
5. **At the end** k6 prints a per-step table and writes everything to
   `loadtest/results/summary.json` (or `<RUN>.json` for a named run).
6. **`make chart`** reads that file, asks Prometheus for the gateway's time to
   first token over each step's time window, prints a table and draws
   `docs/images/latency-throughput.png`.

Why TTFT comes from the gateway and not from k6: k6 gets a streamed answer as
one body after the last byte, so it cannot see when the first token arrived.
The gateway timestamps each chunk as it passes (ADR-003), so its histogram
holds the real TTFT.

## Reading the output

```
step  offered/s  done/s  failed  dropped  cut off  p50 s   p99 s   tokens/s
1         0.50    0.53    0.0%        0        0    1.22    1.41        4.8
2         1.00    1.03    0.0%        0        0    1.20    1.55        8.8
3         2.00    2.03    0.0%        0        0    3.22    5.52       17.5
4         4.00    2.57    0.0%       25       18   12.38   21.03       21.7
```

That is a real run, against the stand-in model server used to build this
(it lets two requests run at once and queues the rest, as Ollama does with
`OLLAMA_NUM_PARALLEL=2`), with 30 s steps. Your numbers will differ; the shape
is the point.

- **offered/s and done/s:** steps 1 to 3 complete what they are offered. Step 4
  is offered 4 per second and completes 2.57: the excess queues.
- **p50 and p99** (seconds, successful answers): flat at about 1.2 s while
  the model keeps up, then 3.2 s at step 3, where the two slots are nearly
  always busy and requests start to wait, then 12 s at step 4. The knee is
  between 1 and 2 requests per second.
- **tokens/s:** grows with the load until step 3, then barely moves (17.5 to
  21.7). That plateau is the capacity in tokens per second.
- **dropped:** requests k6 could not start on time, because every one of its
  virtual users was waiting on a slow answer. A sign of deep saturation.
- **cut off:** requests still running when the gap ended. k6 interrupted them,
  so their latency (the worst of the step) is missing from p50 and p99. When
  this column is not zero, the step's p99 is better than reality; rerun with
  a longer `STEP_GAP` to measure it fully.
- **failed:** anything other than a complete 200. Should be 0 below the knee.

The chart's left panel plots p50, p99 and TTFT against tokens per second, one
point per step, labelled with the offered rate; the right panel plots offered
against completed requests per second, with a dotted line where the two are
equal. Two things to know about the TTFT lines: they are estimates from
histogram buckets (so at low load the p99 sits exactly on a bucket edge such
as 1.0 s), and they include cut-off requests, which end-to-end latency does
not, so near saturation TTFT p99 can exceed end-to-end p99.

## Run it on your laptop

### 1. Start the stack and wait for the model

```bash
make up
make logs          # wait for model-pull to finish, then Ctrl-C
```

### 2. Create the load test tenant and key

The budget is far beyond what a laptop model can produce, so the limiter never
engages. If it did, 429s (answered in milliseconds without touching the model)
would make the results look better than the model is, so the script fails the
run on the first one.

```bash
make admin ARGS="set-tenant loadtest --tokens-per-minute 10000000"
make admin ARGS="create-key loadtest"
export MAF_KEY=...   # the key it printed; it is shown once
```

### 3. A short trial run

```bash
make loadtest RATES=0.5,1 STEP_DURATION=20s STEP_GAP=20s
```

About a minute. It checks that everything is wired up before the long run.

### 4. The baseline run and the chart

```bash
make loadtest      # about 7.5 minutes with the defaults
# wait about a minute: metrics reach Prometheus in 15 s pushes and scrapes
make chart
# then open docs/images/latency-throughput.png
```

Leave the laptop alone during the run (plugged in, no other heavy programs):
anything else using the CPU shows up as latency. If the knee is not inside the
range (latency still flat at 4 req/s, or already high at 0.25), adjust
`RATES` and run again, for example `make loadtest RATES=0.1,0.2,0.4,0.8`.

To publish it, commit the PNG and add it to the README with one line saying
which machine, model and settings it came from.

### 5. Check these, which could not be checked without a real model

```bash
# a) Where the knee is, and whether the default RATES bracket it.
# b) Ollama's concurrency: with several requests in flight, do they run in
#    parallel or one at a time? The p50 at the lowest steps against the
#    single-request time from the telemetry walkthrough tells you.
# c) Does every streamed answer end with a usage chunk? If done/s is low but
#    failed is high with no gateway errors in `make logs`, Ollama is not
#    sending usage, and "answer completed with usage" fails.
# d) The TTFT lines in the chart against the dashboard's TTFT panel for the
#    same minutes: they should agree.
```

## Settings

All optional except `MAF_KEY`; pass them to `make loadtest` as shown above.

| Variable | Default | What it changes |
|---|---|---|
| `RATES` | `0.25,0.5,1,2,4` | Offered requests per second, one step each. Below 1, any value; from 1 up, whole numbers. |
| `STEP_DURATION` | `60s` | Length of each step. Shorter is noisier at p99. |
| `STEP_GAP` | `30s` | Pause after each step; raise it when "cut off" is not 0. |
| `MAX_TOKENS` | `128` | Output cap per request. Keep it the same between runs you compare. |
| `STREAM` | `true` | `false` sends non-streamed requests (no TTFT). |
| `MODEL` | `qwen2.5:0.5b` | The model name sent to the gateway. |
| `RUN` | `summary` | Names the results file, `loadtest/results/<RUN>.json`, so runs can be compared (`make chart RUNS="a b"`; see the [queue walkthrough](phase-1-queue.md)). |

## Security notes

- The key travels only in the `Authorization` header. The script never prints
  it and the summary never contains it. Do not add `--http-debug=full` to a k6
  run with a real key: that option prints request headers.
- The load test tenant has a huge budget. That is fine on a laptop stack that
  only listens on 127.0.0.1; on anything shared, revoke its key after the run
  (`make admin ARGS="revoke-key key_xxxxxxxx"`).

## What was checked, and what was not

Checked on the local stack with the stand-in model server (the gateway image
built from this branch, Redis, Prometheus, k6 2.4.0 in its container):

- A stepped run (0.5, 1, 2, 4 req/s, 30 s steps): no failures, the knee at
  2 req/s, dropped and cut-off requests at 4 req/s, TTFT per step from
  Prometheus, and the chart drawn.
- A non-streamed run: usage parsed from the JSON body.
- No `MAF_KEY`: k6 stops before sending a request.
- A tenant with a 600 tokens/minute budget: the run fails with exit code 99 on
  the `budget_rejections` threshold.
- `make up` does not start k6; no API key in the k6 or gateway logs.

Not checked (needs your laptop, step 5 above): real latencies and the knee,
Ollama under concurrent requests, its usage chunk on every stream, and the
published chart.

## Next slice (roadmap Phase 1, step 7): done

**Batching experiment:** done, see the [queue walkthrough](phase-1-queue.md).
Runs can now be named (`RUN=parallel-2`) and drawn together
(`make chart RUNS="parallel-1 parallel-2" CHART=name`), which is how that
experiment compares batch sizes against this baseline.
