# ADR-005: Load testing with k6, step by step at fixed request rates

- Status: Accepted
- Date: 2026-12-10
- Authorship: written by Claude. Connor delegated the writing of the project's
  ADRs on 2026-12-10 ("Finish the decision notes for me using best judgement
  and current practices", and, by voice the same day, asked that the docs
  "give the why behind it and make details about why we made those
  decisions") instead of writing them himself, as `CLAUDE.md` otherwise asks.
  Accepted when its PR merged, on Connor's instruction the same day to "keep
  building and merging". The decisions match the code merged with it; Connor
  reviews them after the fact and can supersede any of them with a new ADR.
- Code: `loadtest/chat.js`, `loadtest/chart.py`, `infra/docker-compose.yml`
  (the `k6` service), `Makefile` (`loadtest`, `chart`)
- Walkthrough: `docs/walkthroughs/phase-1-loadtest.md`

## Context

Phase 1 step 8 (`docs/ROADMAP.md`): "Load test with k6. Publish the chart."
The phase's gate: "a k6 run produces a latency/throughput chart that lives in
the README". `docs/PLAN.md` asks for "a real latency/throughput curve", and the
roadmap's reading list points at "The Tail at Scale" for why p99 matters.

The chart has a second job. Step 7, batching, is about serving more requests
with the same model. Whether it does can only be judged against numbers taken
before it, under the same load, so this test runs first and its chart is the
baseline.

What the test has to show: for a range of loads, how long requests take (p50,
p99, and time to first token) and how much work gets done (requests and output
tokens per second). Plotted together, latency stays roughly flat while the
model keeps up and then climbs steeply once requests start waiting for each
other. Where it climbs is the model's capacity on that machine.

## Decision

1. Use k6, run from its container on the stack's network.
2. Generate load as an open model: fixed arrival rates, one step per rate.
3. Measure end-to-end latency in k6, and time to first token from the
   gateway's own histogram.
4. Run as a dedicated tenant whose budget is out of reach, and fail the run on
   any budget rejection.
5. Report what is missing from the latency numbers (dropped and cut-off
   requests), not only what was measured.
6. Draw the chart with a small Python script that runs outside the workspace.
7. Commit the chart from Connor's laptop, never one made against a stand-in
   model.

## 1. k6, in a container, on the stack's network

### How it works

`infra/docker-compose.yml` defines a `k6` service with the `loadtest` profile,
image `grafana/k6:2.4.0`. Services with a profile are not started by
`docker compose up`, so `make up` is unchanged. `make loadtest` runs it once
with `docker compose --profile loadtest run --rm k6`. It reaches the gateway at
`http://gateway:8000`, the same way any client inside the stack would, and
writes `loadtest/results/summary.json` through a bind mount.

### Why

- k6 was the roadmap's choice and is a good one for this job: one binary, a
  scheduler built for arrival-rate tests (§2), percentiles and per-scenario
  breakdowns built in, and low overhead per request (Go), so the load generator
  is not the bottleneck on the same laptop as the model.
- In a container, at a pinned version, like every other service in the stack:
  nothing to install on the laptop and the same k6 for every run.
- On the compose network, not through `localhost:8000`: on macOS, a container
  reaching the host's published port goes through Docker Desktop's port
  forwarding, which adds latency and a second network hop to every number.
  Inside the network, the path is container to container.
- `--user "$(id -u):$(id -g)"`: k6's image runs as its own user, which on Linux
  cannot write to a directory owned by you. Running as you makes the results
  file yours.

### Alternatives

- Locust (Python). PLAN.md allows it. Its classic mode is a closed model (a
  fixed number of users, §2), and Python's per-request overhead is higher. It
  would fit if test logic needed Python libraries; this test does not.
- `hey` or `wrk`. Fine for raw request rates, but they cannot parse a streamed
  answer to count tokens or check that it completed, and they report less.
- Running k6 from the laptop directly (`brew install k6`). Works, and the
  walkthrough shows how, but then the k6 version depends on the machine.

## 2. An open model: fixed arrival rates, one step per rate

### How it works

Each rate in `RATES` (default `0.25,0.5,1,2,4` requests per second) is one
k6 scenario using the `constant-arrival-rate` executor. A step offers its rate
for `STEP_DURATION` (60 s), then a gap of `STEP_GAP` (30 s) lets requests that
are still running finish before the next step starts. Every measurement is
tagged with its step, so the summary reports each step on its own.

### Why

This is the most important choice in the test. There are two ways to generate
load:

- Closed model: N virtual users, each sends a request, waits for the answer,
  sends the next. When the system slows down, each user waits longer, so fewer
  requests arrive. The test backs off exactly when the system is struggling,
  and the queue that would form in reality never forms. The result looks
  better than reality, most of all at the tail. This error is known as
  "coordinated omission".
- Open model: requests arrive on a schedule that does not depend on how fast
  the answers come back, as they do from many independent users. If the model
  is slower than the arrival rate, requests queue, and the test sees the queue
  as rising latency.

Real traffic to a gateway is open: one user's request does not wait for
another's answer. So the test is open. When k6 has no free virtual user to
start a request on time (because all of them are waiting on slow answers), it
records a "dropped iteration" instead of quietly sending later; dropped
requests are reported (§5).

Steps rather than one continuous ramp, because each point on the chart should
be a steady state: a minute at one rate gives a stable p99 for that rate.
During a ramp, the rate is always changing and a request's latency reflects
the queue left by the earlier, lower rate. The gap between steps keeps the
queue from one step out of the next.

The default rates are a doubling series. A laptop CPU running `qwen2.5:0.5b`
is expected to saturate somewhere between 0.25 and 4 requests per second at
128 output tokens; doubling covers that range in five steps and puts the knee
between two points. `RATES` is the knob when it does not.

### Tradeoffs

- A default run takes about 7.5 minutes (five steps of 60 s plus 30 s gaps).
  Shorter steps give noisier p99s: with 15 requests in a step, p99 is just the
  slowest one.
- 60 s is not long enough to see slow drift (memory growth, thermal
  throttling on a laptop). That is a soak test, and not what this chart is for.

### Alternatives

- `ramping-arrival-rate` (one continuous ramp). Shorter to run, but no steady
  state per point, for the reason above.
- A closed model with think time. Useful for modelling chat users who read each
  answer before typing; for capacity it hides queueing, as above.

## 3. End-to-end latency from k6, time to first token from the gateway

### How it works

k6 records each request's full duration, and the script keeps a separate
`chat_ok_duration` for successful answers only, so a fast 502 cannot make the
curve look better. It also parses each answer: for a stream, it reads the
events, requires `data: [DONE]` and no in-band error, and takes the token
count from the final usage chunk (it asks for one with
`stream_options.include_usage`). Requests are capped at `MAX_TOKENS` (128)
output tokens.

`loadtest/chart.py` then asks Prometheus for the gateway's time-to-first-chunk
histogram (ADR-003) over each step's time window, for the load test tenant
only, and computes p50 and p99 from it.

### Why

- k6 cannot time the first token. Its HTTP client hands the script a streamed
  answer as one body once it has all arrived, so the only early timestamp it
  has is the first response byte. The gateway sends its headers once the model
  server has sent its own, which for some servers happens before the first
  token. So k6's "waiting" time is a lower bound on TTFT, not TTFT.
- The gateway already timestamps the first chunk as it arrives (ADR-003). That
  is the real TTFT, missing only the hop from gateway to client, which inside
  the compose network is well under a millisecond.
- The tenant label (ADR-004) keeps other traffic on the stack out of the
  numbers, which is why the test runs as its own tenant.
- Successful answers only, and only complete ones: a load test that counts
  failures as fast responses rewards the system for failing.
- A fixed output cap: on a CPU, generation time grows with every token, so
  answers of different lengths would mix "longer answer" into "slower system".
  128 tokens is long enough that generation dominates prefill, as it does in
  chat.

### Tradeoffs

- The TTFT percentiles are estimates from histogram buckets (1, 2.5, 5, 10,
  30 s, ...), interpolated within a bucket. A p99 between 2.5 and 5 s is
  reported as some value in between. At low load, every TTFT falls in one
  bucket and the p99 sits on its upper edge (for example exactly 1.0 s). Read
  them as approximate; the end-to-end numbers from k6 are exact.
- The TTFT histogram includes requests k6 later cut off (§5), and the
  end-to-end numbers do not, so at saturation TTFT p99 can come out above
  end-to-end p99. The two are measured over different sets of requests.
- The gateway pushes metrics every 15 s and Prometheus scrapes every 15 s, so
  the chart script should run about a minute after the test, while the stack
  is still up.

### Alternatives

- The `xk6-sse` k6 extension, which can time each event. It needs a custom k6
  binary built with `xk6`, which the stock image is not. Worth it if
  client-side TTFT ever matters more than the gateway's (for example through
  a proxy that buffers), not now.
- Non-streamed requests only. Simpler, but TTFT is the latency users notice
  most, and streamed is how chat clients call the gateway. `STREAM=false`
  runs the non-streamed variant when needed.

## 4. A dedicated tenant with an out-of-reach budget

### How it works

The walkthrough creates tenant `loadtest` with 10,000,000 tokens per minute and
a key for it, exported as `MAF_KEY`. The script fails the whole run if any
request gets a budget rejection (429), through the threshold
`budget_rejections: count==0`.

### Why

A 429 is answered in milliseconds without touching the model, so budget
rejections make a load test look faster and lighter than the model really is.
The test is about the model and the gateway, not about the limiter, so the
limiter must never engage, and if it does the run should say so loudly rather
than produce a wrong chart. A separate tenant also keeps the test's usage out
of real tenants' buckets, and labels its telemetry (§3).

## 5. Report what is missing from the latency numbers

### How it works

For each step, the summary and the chart show, beside the latencies, how many
requests failed, how many k6 dropped (could not start on time), and how many
were cut off (still running when the step's gap ended, so k6 interrupted
them).

### Why

Requests that never got a latency are exactly the slowest ones. Leaving them
out silently makes p99 look better than it was at saturation, which is the
point of the chart where it matters most. Showing the counts beside the
numbers makes that bias visible. A step with many cut-off requests can be
measured fully by running again with a longer `STEP_GAP`.

## 6. The chart script runs outside the workspace

### How it works

`loadtest/chart.py` declares its one dependency, `matplotlib==3.11.2`, in a
PEP 723 inline metadata block. `uv run loadtest/chart.py` (or `make chart`)
reads that block and runs the script in a cached throwaway environment.

### Why

The plotting library is only needed by whoever draws the chart. As a workspace
dependency it would be in `uv.lock` and, through the gateway's dev
dependencies, in every CI run. Inline metadata keeps it pinned and
reproducible without touching the gateway at all.

## 7. The committed chart comes from Connor's laptop

The pipeline was checked in this repository's build environment against a
stand-in model server that imitates Ollama's streaming and queues past two
concurrent requests. The chart it produced shows the expected shape (flat, then
a knee at 2 requests per second), which shows the tooling works. Its numbers
say nothing about a real model, so it is not committed. The README's chart is
the one `make loadtest && make chart` produces on the laptop with Ollama, and
the README says which machine and model it came from.

## Consequences

- Batching (step 7) has a baseline to beat, taken with the same script and
  settings. The batching change should be judged with the same `RATES`,
  `STEP_DURATION` and `MAX_TOKENS`.
- The capacity number from the chart (the rate at the knee) is the input for
  sensible tenant budgets: the sum of tenants' tokens per minute should not
  promise much more than the model can deliver.
- A run on a laptop is not a benchmark of the model or the hardware: other
  programs, power settings and temperature all change the numbers. Runs are
  comparable with each other on the same machine, in the same conditions.

## How this is checked

- Against the stand-in model: a full stepped run showed the knee, zero
  failures below it, dropped and cut-off requests at saturation, and TTFT from
  Prometheus per step; a non-streamed run parsed usage; a run without
  `MAF_KEY` stopped before sending anything; a run as a tenant with a tiny
  budget failed with exit code 99 on the `budget_rejections` threshold; `make
  up` did not start k6; the gateway and k6 logs held no API key.
- Not checkable here: real latencies, Ollama's behaviour under concurrent
  requests, and the published chart. The walkthrough's step 5 lists them.

## Revisit when

- Batching (step 7) lands: rerun, compare, and add the batched curve to the
  chart.
- The model moves to a GPU server (vLLM, later phases): rates and output caps
  go up by orders of magnitude, and the defaults need to follow.
- Client-side TTFT matters (a buffering proxy in front of the gateway): build
  k6 with `xk6-sse`.
