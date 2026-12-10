# mini-ai-factory

A laptop-scale model of an enterprise AI factory: an inference gateway with
real telemetry, a network-operations agent, guardrails tested by a red-team
suite, and zero-trust networking with Cilium and eBPF.

The idea behind it: in an AI factory the GPUs are the easy part. The hard part
is everything around them, namely the fabric, the security and the
observability. None of that needs a GPU, so this project builds each of those
layers on one laptop, with the same open-source pieces enterprise platforms
build on (OpenTelemetry, MCP, NeMo Guardrails, Cilium/eBPF), and measures what
each layer costs and what it stops.

## Status

| Phase | What it proves | State |
|---|---|---|
| 0. Foundation | The repo is safe to build in: locked deps, hardened CI, secret scanning in three layers | Done |
| 1. Inference gateway and telemetry | Latency and throughput of a local model, measured properly (p50/p99, TTFT) | Built: OpenAI-compatible gateway with streaming, OpenTelemetry traces and metrics, the `make up` stack with a Grafana dashboard, per-tenant API keys and token budgets, a fair queue for the model's parallel slots, and the k6 load test. Left: the charts from laptop runs against the real model |
| 2. Network-ops MCP server | An agent answers questions from live switch data, and cannot change config without approval | Planned |
| 3. Guardrails and red team | Attack success rate before and after guardrails, mapped to OWASP LLM Top 10 and MITRE ATLAS | Planned |
| 4. Kubernetes, Cilium, eBPF | A guardrail bypass still cannot exfiltrate data, because the network says no | Planned |
| 5. Console and capacity planner | Cost per million tokens at a given latency SLO | Planned |

Full plan: [docs/PLAN.md](docs/PLAN.md) (what each layer is) and
[docs/ROADMAP.md](docs/ROADMAP.md) (how and when it gets built).

## Architecture

Where it is heading. Dashed links are planned; solid ones exist today.

```mermaid
flowchart LR
    client["Client<br/>(any OpenAI SDK, k6, agent)"] --> gw["Gateway<br/>FastAPI, OpenAI-compatible API"]
    gw --> model["Model server<br/>Ollama (local), vLLM later"]
    gw --> otel["OpenTelemetry Collector<br/>Prometheus, Tempo, Grafana"]
    gw --> redis["Redis<br/>API keys, token budgets"]
    agent["Network-ops MCP agent"] -.-> gw
    agent -.-> switch["Cisco DevNet NX-OS sandbox"]
    guard["Guardrails"] -.- gw
```

Every model call goes through the gateway. That makes it the one place to
enforce validation, limits, telemetry and guardrails, and in Phase 4 the only
workload the network allows to reach the model.

## What is built so far

**Gateway** (`services/gateway`): `POST /v1/chat/completions`, compatible with
OpenAI's API, forwarding to Ollama. It validates every request against an
allow-list of fields, forwards only what it validated, streams answers as
server-sent events, maps each upstream failure to its own error, and never
puts prompt text in an error message. Walkthrough:
[docs/walkthroughs/phase-1-gateway.md](docs/walkthroughs/phase-1-gateway.md).

**Telemetry and the local stack** (`services/gateway/src/gateway/telemetry.py`,
`infra/`): every model call is a trace and a set of OpenTelemetry metrics
named by the GenAI semantic conventions: call duration, time to first chunk,
time per output chunk, and token counts, as histograms so p50 and p99 can be
read. Never prompt or answer text. `make up` runs Ollama, the gateway, an
OpenTelemetry Collector, Prometheus, Tempo and Grafana with one dashboard.
Why: [ADR-003](docs/adr/003-telemetry-with-opentelemetry.md). Walkthrough:
[docs/walkthroughs/phase-1-telemetry.md](docs/walkthroughs/phase-1-telemetry.md).

**API keys and token budgets** (`tenants.py`, `budget.py`, `admin.py`):
each request needs a tenant's API key (`Authorization: Bearer`, as OpenAI
clients send it), stored in Redis only as a SHA-256 hash. Each tenant has a
token bucket in Redis, updated atomically by a Lua script: a request reserves
its estimated cost before the model is called, gets 429 with `Retry-After`
if it does not fit, and is charged its real token count afterwards. If Redis
is down, requests are refused, not let through. Why:
[ADR-004](docs/adr/004-tenant-keys-and-token-budgets-in-redis.md).
Walkthrough: [docs/walkthroughs/phase-1-budgets.md](docs/walkthroughs/phase-1-budgets.md).

**Load test** (`loadtest/`): `make loadtest` runs k6 against the stack at a
series of fixed request rates, one minute each, and `make chart` draws latency
(p50, p99, time to first token) against delivered tokens per second. Requests
arrive on a schedule whatever the latency, as real users' do, so queueing
shows up instead of the test slowing down with the model. The chart will
appear here once it has been run against the real model on a laptop. Why:
[ADR-005](docs/adr/005-load-testing-with-k6.md). Walkthrough:
[docs/walkthroughs/phase-1-loadtest.md](docs/walkthroughs/phase-1-loadtest.md).

**Batching and a fair queue**: Ollama batches the requests it runs together
(`OLLAMA_NUM_PARALLEL` of them, 2 by default), which is where batching
happens with this model server. The gateway admits that many requests at
once and queues the rest itself, taking turns between tenants, so one tenant's
burst delays that tenant rather than everyone. The queue is bounded (503 with
`Retry-After` past 100 waiting or 60 s), and its depth, wait and rejections
are on the dashboard. The load test compares 1, 2 and 4 slots on one chart.
Why: [ADR-006](docs/adr/006-batching-as-parallel-slots-and-a-fair-queue.md).
Walkthrough: [docs/walkthroughs/phase-1-queue.md](docs/walkthroughs/phase-1-queue.md).

**Supply-chain and secret hygiene** (Phase 0):

- One `uv.lock` for every service; CI fails if it is stale.
- CI runs with a read-only token, every third-party action pinned to a commit
  SHA, no credentials left on disk after checkout.
- Secrets are caught in three layers: a gitleaks pre-commit hook, a CI job
  that scans every commit in a pull request (so a secret added and then
  deleted still fails the build), and GitHub push protection, a repository
  setting that rejects known token formats on push.

## Quickstart

Needs [uv](https://docs.astral.sh/uv/) and, to talk to a real model,
[Ollama](https://ollama.com).

```bash
make setup                 # install deps and the pre-commit hooks
make lint                  # ruff lint and format check (what CI runs)
make test                  # pytest, no model needed
ollama pull qwen2.5:0.5b   # a small model for trying it out
make run                   # gateway on http://127.0.0.1:8000, docs at /docs (no API keys)
```

Then:

```bash
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model": "qwen2.5:0.5b", "messages": [{"role": "user", "content": "hello"}]}'
```

Or run the whole stack in Docker (model included, no Ollama install needed).
Its gateway requires an API key, so create one and add it to the same `curl`
as `-H "Authorization: Bearer $MAF_KEY"`:

```bash
make up                    # Ollama, gateway, Redis, collector, Prometheus, Tempo, Grafana
                           # dashboard at http://localhost:3000
make admin ARGS="set-tenant dev --tokens-per-minute 100000"
make admin ARGS="create-key dev"   # prints the key once
make loadtest              # k6 baseline run (needs a key for a load test tenant, see its walkthrough)
make chart                 # docs/images/latency-throughput.png from that run
make up OLLAMA_NUM_PARALLEL=4   # batch size; compare runs with RUN=... and make chart RUNS=...
make down                  # stop; downloaded model, keys and stored data are kept
```

## Repository layout

```
services/<name>/     one package per layer, each with src/, tests/ and a Dockerfile
infra/               docker-compose stack and the configs of its services
docs/adr/            architecture decision records: what was decided, why, tradeoffs
docs/walkthroughs/   how each phase's code works, line by line, and how to verify it
docs/PLAN.md         what the project is
docs/ROADMAP.md      phases, gates and dates
.github/workflows/   CI: lint, tests, secret scan
```

## Design decisions

Every significant choice has an ADR with the context, the decision, the
tradeoffs and the alternatives considered:

- [ADR-000](docs/adr/000-monorepo-and-tooling.md): monorepo, uv workspace, FastAPI, Ruff, pytest, CI hardening
- [ADR-001](docs/adr/001-secret-scanning-and-commit-hooks.md): secret scanning and commit hooks, in three layers
- [ADR-002](docs/adr/002-gateway-proxies-openai-compatible-upstream.md): the gateway as a validating proxy to an OpenAI-compatible model server
- [ADR-003](docs/adr/003-telemetry-with-opentelemetry.md): gateway telemetry with OpenTelemetry and the GenAI conventions, exported through a collector
- [ADR-004](docs/adr/004-tenant-keys-and-token-budgets-in-redis.md): tenant API keys hashed in Redis, and token budgets as a Redis token bucket with reserve-then-settle
- [ADR-005](docs/adr/005-load-testing-with-k6.md): k6 load test at fixed arrival rates, one steady step per rate; TTFT from the gateway's histogram, not the client
- [ADR-006](docs/adr/006-batching-as-parallel-slots-and-a-fair-queue.md): batching as Ollama's parallel slots, and a bounded, per-tenant round-robin queue in the gateway

## Security

The threat model the project builds toward is in [SECURITY.md](SECURITY.md).
