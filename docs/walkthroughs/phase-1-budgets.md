# Phase 1 walkthrough: API keys and token budgets

How the gateway now decides who is calling and how much of the model they may
use, what happens to one request on its way through, what is in Redis, and
how to try it on your laptop. The decisions and their tradeoffs are in
[ADR-004](../adr/004-tenant-keys-and-token-budgets-in-redis.md); this document
is the "how does it actually work" companion. It builds on the
[telemetry walkthrough](phase-1-telemetry.md).

Status as of 2026-12-10: Phase 1 build-order step 6 is done. It was run end to
end on the local stack with a fake model server in place of Ollama (see "What
was checked"). Step 8, the k6 load test, followed in
[the load test walkthrough](phase-1-loadtest.md); step 7, batching, is next.

## What exists now

```
services/gateway/src/gateway/
├── tenants.py      tenants and API keys in Redis; the auth dependency           (new)
├── budget.py       the token bucket (Lua), reserve and settle, cost estimate     (new)
├── admin.py        the gateway-admin command                                     (new)
├── errors.py       GatewayError: an exception that becomes an OpenAI-style error (new)
├── main.py         auth before the route, reserve before the model, settle after
├── config.py       + GATEWAY_AUTH_MODE, GATEWAY_REDIS_URL,
│                     GATEWAY_BUDGET_DEFAULT_COMPLETION_TOKENS
└── telemetry.py    + tenant id on spans and metrics, gateway.budget.rejections
services/gateway/tests/test_budgets.py                                            (new)
infra/docker-compose.yml   + redis service; the gateway waits for it
infra/grafana/dashboards/gateway.json   + two panels: tokens/s and rejections by tenant
.gitleaks.toml             a secret-scan rule for the key format                  (new)
Makefile                   + make admin; make run turns keys off
```

## Three words first

- **Tenant:** one customer of the gateway (a team, an app, the load test).
  It has a budget and one or more keys. Only an operator creates tenants,
  with `gateway-admin`.
- **API key:** `maf_` plus 43 random characters, sent as
  `Authorization: Bearer <key>`, exactly where every OpenAI client library
  already puts its key. A client switches to the gateway by changing its base
  URL and its key, nothing else.
- **Token budget:** a token bucket. It holds up to `burst` tokens and refills
  at `tokens_per_minute / 60` per second. A request takes its cost out; if
  the bucket is short, the request waits (429 and `Retry-After`). "Tokens"
  here are model tokens, prompt plus answer, not requests.

## One request, step by step

Follow `POST /v1/chat/completions` with a key, through `main.py`:

1. **Who is calling** (`tenants.current_tenant`, a FastAPI dependency).
   FastAPI resolves dependencies before it reads the body, so this runs first.
   It splits the `Authorization` header into scheme and key, rejects anything
   that is not `Bearer maf_...` without touching Redis, then hashes the key
   with SHA-256 and looks the hash up: `maf:apikey:{hash}` gives the tenant
   id, `maf:tenant:{id}` gives its budget. No match: 401, with
   `WWW-Authenticate: Bearer` (HTTP requires that header on a 401) and code
   `invalid_api_key` (what OpenAI returns). Redis unreachable: 503.
2. **Is the body valid** (FastAPI, `schemas.ChatCompletionRequest`). Same as
   before. A bad body from a caller with a valid key still gets 400.
3. **Can the tenant afford it** (`budget.TokenBudget.reserve`). The cost is
   the prompt estimate (about 4 characters per token, plus 4 per message for
   the chat template's role markers) plus `max_tokens`, or 512 if the client
   did not set it. One Lua script call in Redis brings the bucket up to date
   and either takes the cost out or says how long until it would fit. Short:
   429 with `Retry-After`, and the model is never called. Bigger than the
   whole bucket: 429 without `Retry-After`, since waiting cannot help.
4. **The model call** goes exactly as before, measured by
   `ChatCallTelemetry`, which now also carries the tenant id.
5. **Headers on the way out:** `x-ratelimit-limit-tokens` (the burst) and
   `x-ratelimit-remaining-tokens` (what was left after reserving). These are
   OpenAI's header names, so clients that pace themselves on them work
   unchanged.
6. **Settle, after the response** (`main.settle_call`, a background task).
   Starlette runs it once the last byte has gone, so by then the model has
   reported its token counts and the client is not kept waiting. It works out
   what the call really used (next section) and gives back, or takes, the
   difference from the reservation.

A refused request (401, 429, 503) is not a chat call: no `chat` span, no
`gen_ai.*` metrics. The HTTP server span still records its status, and a 429
from the budget also adds 1 to `gateway.budget.rejections`.

## What a call is charged

`budget.tokens_used` decides, first match wins:

| What happened | Charged | Why |
|---|---|---|
| The model server reported usage | prompt + completion tokens | Exact; the model server has the tokenizer |
| Streamed chunks arrived, no usage | prompt (reported or estimated) + 1 per chunk | Ollama sends one token per chunk |
| Upstream unreachable, refused (4xx) or failed (5xx) | 0 | Nothing was generated; not the tenant's fault |
| Client hung up before any output | the prompt estimate | Generation stopped, but the model had started reading |
| Anything else (a timeout, an answer without usage) | the reservation | The model was busy; the gateway cannot say how much |

Streamed answers are charged exactly only when the client asks for
`"stream_options": {"include_usage": true}`. Without it, the chunk count is
a close estimate.

## The bucket, with numbers

Tenant `demo`: 600 tokens per minute (10 per second), burst 400.

- Idle for a while: the bucket is full, 400.
- A request with a 40-character prompt and `max_tokens` 300 reserves
  `ceil(40/4) + 4 + 300 = 314`. Admitted; 86 left; the response says
  `x-ratelimit-remaining-tokens: 86`.
- The model answers with 60 tokens and reports usage: 14 prompt + 60
  answer = 74. Settling gives back `314 - 74 = 240`: the bucket is at 326,
  plus whatever refilled meanwhile.
- A second request reserving 314 at the same moment as the first would have
  found 86: 429, `Retry-After: 23` (228 tokens short at 10 per second,
  rounded up).
- A request with `max_tokens` 1000 always needs more than 400: 429 with no
  `Retry-After`, and a message saying it exceeds the burst.
- A client that sets no `max_tokens` reserves 512 + prompt. If that is more
  than the burst (as here), it is refused outright: give such a tenant a
  burst above `GATEWAY_BUDGET_DEFAULT_COMPLETION_TOKENS`, or have the client
  set `max_tokens`.
- If a call uses more than it reserved (no `max_tokens`, a long answer), the
  bucket can go below zero. The tenant then waits that debt off before the
  next request fits. The model did that work, so it is charged.

Why the bucket arithmetic is a Lua script in Redis and not Python in the
gateway: with two gateway replicas (Phase 4), both could read "400 left" and
both admit a 314-token request. Redis runs a script with nothing else
interleaved, so the read, the decision and the write are one step. The
script also reads the time from Redis (`TIME`), so replicas with slightly
different clocks agree on how much has refilled. A bucket that would be full
is left to expire, because a missing bucket is treated as full.

## What is in Redis

```
maf:tenants                SET     tenant ids
maf:tenant:{id}            HASH    tokens_per_minute, burst, created_at
maf:tenant:{id}:keys       SET     that tenant's key ids
maf:apikey:{sha256 hex}    HASH    tenant_id, key_id, created_at
maf:keyid:{key id}         STRING  the sha256 hex, so revoke works by id
maf:bucket:{id}            HASH    tokens, ts (seconds, from Redis's clock)
```

There is no key anywhere in it, only hashes. Look for yourself with
`docker compose -f infra/docker-compose.yml exec redis redis-cli keys 'maf:*'`
and `... hgetall maf:bucket:demo`.

Redis runs with an append-only file (`--appendonly yes --appendfsync
everysec`): every write is logged and replayed on start, so tenants and keys
survive `make down` and `make up`. `make clean-data` deletes them.

## Run it on your laptop

### 1. Start the stack and create a tenant

```bash
make up
make admin ARGS="set-tenant demo --tokens-per-minute 600 --burst 400"
make admin ARGS="create-key demo"
# Key id: key_xxxxxxxx
# API key (shown once, store it now): maf_...
export MAF_KEY=maf_...     # paste it
make admin ARGS="list"
```

`make admin` runs `gateway-admin` inside the gateway container, which already
knows where Redis is. The key is printed once; nothing can show it again.

### 2. See each answer

```bash
URL=http://localhost:8000/v1/chat/completions
BODY='{"model": "qwen2.5:0.5b", "max_tokens": 100, "messages": [{"role": "user", "content": "Say hello"}]}'

# No key: 401
curl -s -i $URL -H 'content-type: application/json' -d "$BODY" | head -n 1

# With the key: 200, and the rate-limit headers
curl -s -i $URL -H "Authorization: Bearer $MAF_KEY" -H 'content-type: application/json' -d "$BODY" \
  | grep -iE '^HTTP|x-ratelimit'

# Five at once against a 400-token burst: some 200s, then 429s
for i in 1 2 3 4 5; do
  curl -s -o /dev/null -w '%{http_code} ' $URL -H "Authorization: Bearer $MAF_KEY" \
    -H 'content-type: application/json' -d "$BODY" &
done; wait; echo

# A 429's details: how long to wait, and why
curl -s -i $URL -H "Authorization: Bearer $MAF_KEY" -H 'content-type: application/json' \
  -d '{"model": "qwen2.5:0.5b", "max_tokens": 1000, "messages": [{"role": "user", "content": "hi"}]}'
```

With an OpenAI client library it looks like this; the library raises
`RateLimitError` on a 429 and retries it on its own (twice, by default):

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="maf_...")
client.chat.completions.create(
    model="qwen2.5:0.5b", max_tokens=100, messages=[{"role": "user", "content": "hi"}]
)
```

### 3. Look at it

- Grafana's gateway dashboard has two new panels at the bottom: **Tokens per
  second, by tenant** and **Budget rejections per second, by tenant**.
- Prometheus: `sum by (gateway_tenant_id, gateway_budget_rejection_reason)
  (gateway_budget_rejections_total)`.
- Redis: `make admin ARGS="list"`, and the bucket itself as above.

### 4. Check these, which could not be checked without a real model

```bash
# a) Settlement uses the model's real counts. After one call, the bucket should
#    be down by about usage.total_tokens from the response, not by the 100+
#    that was reserved:
curl -s $URL -H "Authorization: Bearer $MAF_KEY" -H 'content-type: application/json' -d "$BODY" \
  | python3 -c 'import sys,json; print(json.load(sys.stdin)["usage"])'
docker compose -f infra/docker-compose.yml exec redis redis-cli hget maf:bucket:demo tokens

# b) A streamed answer without include_usage is charged prompt estimate + one
#    token per chunk. Compare the drop in the bucket with the number of
#    "data:" lines that carry text.
```

### 5. Revoke the key, and turn keys off

```bash
make admin ARGS="revoke-key key_xxxxxxxx"   # the id from create-key or list
# The next request with that key gets 401, on every replica, immediately.
```

`make run` (the gateway outside Docker) runs with `GATEWAY_AUTH_MODE=disabled`:
no keys, no budgets, no Redis needed. Running uvicorn yourself without that
variable makes the gateway refuse to start, naming `GATEWAY_REDIS_URL`: keys
are on by default so that a forgotten setting never leaves a gateway open.

## How the tests work

`services/gateway/tests/test_budgets.py` runs every case against
**fakeredis**, an in-memory Redis written in Python. Its `[lua]` extra
installs lupa, a real Lua interpreter, so the token-bucket script under test
is exactly the text Redis runs. The `store` fixture switches the settings to
`api_key` and points the app's `get_redis` dependency at the fake, the same
dependency-override trick the upstream tests use.

Time is handled without sleeping: to make the bucket refill, a test moves
the bucket's stored timestamp into the past, which is what a later `TIME`
reading looks like to the script.

Every other test module runs with keys off: an autouse fixture in
`conftest.py` sets `GATEWAY_AUTH_MODE=disabled` and clears the cached
settings around each test. `test_config.py` removes it again to check the
real default.

## What was checked, and what was not

Checked on the local stack (gateway image built from this branch, Redis 8.8.6,
a fake OpenAI-compatible model server instead of Ollama, because the
environment that wrote this cannot download models):

- 401 without a key, with `WWW-Authenticate: Bearer`; 200 with one, with
  the rate-limit headers.
- Three concurrent 355-token requests against a 400-token bucket: one 200,
  two 429s. The Lua script's atomicity, observed.
- 429 for a request larger than the burst, with no `Retry-After`.
- `gateway_budget_rejections_total` in Prometheus by tenant and reason; the
  tenant label on the `gen_ai` series; both new dashboard panels return data
  through Grafana's API.
- Tenants and keys still there after restarting the Redis container.
- Redis stopped: 503 `auth_unavailable`, `/healthz` still 200; Redis started
  again: requests succeed with no gateway restart.
- No `maf_` string in the gateway's logs; only hashes in Redis.

Not checked (needs your laptop, step 4 above):

- Settlement against real Ollama usage counts, streamed and not.
- How the two new panels look in a browser.

## Next slices (roadmap Phase 1, steps 7 and 8)

1. **Batching experiment:** a queue in the gateway, which brings the
   queue-depth metric and panel. The roadmap leaves the batching design and
   its analysis to you.
2. **k6 load test,** whose latency/throughput chart is the Phase 1 gate: done,
   see [phase-1-loadtest.md](phase-1-loadtest.md). It runs as its own tenant
   with a budget large enough never to throttle the test.
