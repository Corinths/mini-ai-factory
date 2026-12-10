# ADR-004: Tenant API keys and token budgets in Redis

- Status: Accepted
- Date: 2026-12-10
- Authorship: written by Claude. Connor delegated the writing of the project's
  ADRs on 2026-12-10 ("Finish the decision notes for me using best judgement
  and current practices", and, by voice the same day, asked that the docs
  "give the why behind it and make details about why we made those
  decisions") instead of writing them himself, as `CLAUDE.md` otherwise asks.
  Accepted when its PR (#6) merged, on Connor's instruction the same day to "keep
  building and merging". The decisions match the code merged with it; Connor
  reviews them after the fact and can supersede any of them with a new ADR.
- Code: `services/gateway/src/gateway/` (`tenants.py`, `budget.py`,
  `admin.py`, `errors.py`, `main.py`, `config.py`, `telemetry.py`),
  `services/gateway/tests/test_budgets.py`, `infra/docker-compose.yml`
  (the `redis` service), `.gitleaks.toml`
- Walkthrough: `docs/walkthroughs/phase-1-budgets.md`

## Context

Phase 1 step 6 (`docs/ROADMAP.md`): "Per-tenant token budgets via an API key
header and a token-bucket rate limiter in Redis. Why Redis rather than
in-memory: it survives a gateway restart and works when you run two gateway
replicas in Phase 4." The roadmap's security angle adds: "API keys hashed at
rest (never stored plaintext)".

Until now the gateway admitted anyone who could reach its port and let one
client use the model for as long as it liked. A laptop model serves a few
tokens per second, so a single client looping requests starves everyone
else, and in Phase 3 "denial of wallet" (an agent tricked into burning its
tenant's budget) is one of the attack families. Something has to say who is
calling and how much of the model they may use.

Constraints:

- **OpenAI clients must keep working unchanged.** They send the key as
  `Authorization: Bearer <key>` and understand 401 and 429 (OpenAI's Python
  library turns them into `AuthenticationError` and `RateLimitError`, and
  retries 429s on its own).
- **Cost is in tokens and is unknown until the answer is done.** A prompt's
  size is known up front only roughly (the gateway has no tokenizer), and the
  answer's size not at all.
- **Two replicas later.** Whatever holds the budgets must be shared and
  updated atomically, or two replicas each admit what only one should.
- **No secrets in logs, telemetry or the repo** (`CLAUDE.md`).

## Decision

1. Clients authenticate with a bearer API key, `maf_` plus 43 random
   characters. Only its SHA-256 hash is stored.
2. Tenants and keys are managed with a CLI, `gateway-admin`, not an HTTP API.
3. Each tenant's budget is a token bucket (tokens per minute, burst), kept in
   Redis and updated by a Lua script.
4. A request reserves its estimated cost before the model is called and
   settles the real cost afterwards; the bucket may go into debt.
5. When Redis cannot be reached, requests are refused (fail closed).
6. Keys are on by default; `GATEWAY_AUTH_MODE=disabled` turns them off for
   `make run`.
7. The tenant id goes on spans and on metrics; rejections get their own
   counter.
8. Redis 8 with append-only persistence, reachable only inside the compose
   network.

## 1. Bearer API keys, stored as SHA-256 hashes

### How it works

`gateway-admin create-key <tenant>` draws 32 bytes from the operating
system's secure random generator (`secrets.token_urlsafe(32)`, 43 URL-safe
characters), prefixes `maf_`, prints the key once and stores only
`sha256(key)` in Redis, mapped to the tenant. On each request,
`tenants.current_tenant` hashes the presented key and looks the hash up. Each
key also has a public id (`key_` plus 8 hex characters) used to list and
revoke it without anyone handling the key itself.

### Why

- **Hashed at rest**, as the roadmap asks: a copy of the Redis data (a
  backup, an exposed port) does not hand out working keys.
- **A fast hash is enough because the keys are random.** Passwords need slow
  hashes (argon2, bcrypt) because people choose guessable ones, and a slow
  hash makes each guess expensive. A 256-bit random key has nothing to guess;
  no hashing speed changes that. A fast hash keeps the per-request lookup
  cheap.
- **Lookup by hash, never comparison.** The gateway never compares a
  presented key with a stored one, so there is no timing side channel to
  protect against.
- **The prefix makes leaks findable.** `.gitleaks.toml` adds a rule for
  `maf_` followed by exactly 43 key characters, to both the pre-commit hook
  and CI. This closes the "custom credential formats" item in ADR-001's
  "Revisit when". It was checked against a freshly generated key (found) and
  the docs' `maf_...` placeholders (not found).
- **Authentication runs before body validation.** It is a FastAPI dependency,
  which FastAPI resolves before reading the body, so an anonymous caller gets
  401 whatever it sends and learns nothing else about the API.

### Tradeoffs

- A lost key cannot be recovered, only replaced. That is the point.
- Every request costs a Redis lookup. On a local network that is well under a
  millisecond, next to model calls of seconds.

### Alternatives

- **JWTs** (signed tokens the gateway verifies without a lookup): no Redis
  read per request, but revoking one before it expires needs a deny list,
  which is a lookup again. Better suited to short-lived tokens from an
  identity provider; possible later if one is added.
- **mTLS client certificates**: strong, but every client needs a certificate
  and OpenAI client libraries do not expect it.
- **Plaintext keys in Redis or an env var**: simpler, ruled out by the
  roadmap and by `CLAUDE.md`.

## 2. A CLI for tenants and keys

### How it works

`gateway-admin` (`admin.py`, installed by `[project.scripts]`) has four
commands: `set-tenant`, `create-key`, `revoke-key`, `list`. On the local
stack `make admin ARGS="..."` runs it inside the gateway container, which
already has `GATEWAY_REDIS_URL`.

### Why

Key management happens a handful of times. An HTTP admin API would be another
endpoint on the network with credentials of its own to protect; a command
that needs shell access to the gateway's host reuses access control that
already exists. Changes apply on the next request on every replica, because
nothing is cached in the gateway.

### Alternatives

An admin HTTP API behind its own key, if self-service sign-up is ever wanted.
Not needed for Phase 1.

## 3. A token bucket in Redis, updated by a Lua script

### How it works

Each tenant has a bucket with capacity `burst` that refills continuously at
`tokens_per_minute / 60` tokens per second. Admitting a request takes its
cost out; if the bucket holds less than the cost, the request gets 429 with
`Retry-After` (seconds until it would fit, rounded up). A request larger than
`burst` gets 429 without `Retry-After`, because waiting cannot help.

The bucket is a Redis hash (`maf:bucket:{tenant}`: tokens, timestamp). The
read-refill-decide-write sequence is one Lua script (`budget.py`), which
Redis runs atomically. The script reads the time with Redis's `TIME` command,
not from the gateway. A bucket that would be full is allowed to expire, since
a missing bucket is treated as full.

### Why

- **Tokens, not requests.** One request can cost 20 tokens or 20,000; the
  model's time grows with tokens. Tokens per minute is also how OpenAI and
  most model APIs state their limits, so clients already know what to do
  with it.
- **Token bucket** allows a burst after a quiet spell and a steady rate
  otherwise, with two numbers that are easy to explain. A fixed window ("N
  per minute, reset on the minute") lets a client spend 2N across a window
  boundary; a sliding log stores every request.
- **Redis, as the roadmap says:** the state survives a gateway restart and is
  shared by replicas.
- **Lua for atomicity.** Two replicas that each read "1,000 left" and each
  admit 900 have spent 1,800. A script runs with nothing else interleaved, so
  that cannot happen. Concurrent requests against the live stack confirmed it:
  three simultaneous 355-token requests against a 400-token bucket gave one
  200 and two 429s.
- **Redis's clock** keeps replicas consistent even if their clocks drift.

### Tradeoffs

- **Redis is now on the request path.** Every chat request makes three small
  Redis round trips (key, tenant, reserve) plus one after the response
  (settle). Section 5 covers what happens when Redis is down.
- **fakeredis in tests.** It runs the real Lua through a real Lua interpreter
  (lupa), but it cannot show behaviour under true multi-process concurrency;
  that rests on Redis's guarantee and on the live check above.

### Alternatives

- **In-process limiter** (a dict in the gateway): no dependency, but resets on
  restart and each replica would hand out the full budget. The roadmap's
  ADR prompt "Redis vs in-process limiter" is answered by those two facts.
- **GCRA** (the generic cell rate algorithm, used by some Redis rate-limit
  modules): equivalent to a token bucket with less state, but harder to
  explain and no easier to make variable-cost.
- **A rate-limit service or API gateway product** (Envoy's rate limit
  service, Kong): the right answer at larger scale, but it would hide the
  mechanism this project exists to show.

## 4. Reserve the estimate, then settle the real cost

### How it works

Before calling the model, the gateway reserves
`prompt estimate + (max_tokens or GATEWAY_BUDGET_DEFAULT_COMPLETION_TOKENS)`.
The prompt estimate is 4 characters per token plus 4 tokens per message
(`budget.estimate_prompt_tokens`). After the response has gone out, a
background task settles: it gives back, or takes, the difference between the
reservation and what the call used. What it used is decided by
`budget.tokens_used`, in order:

1. Usage reported by the model server: prompt plus completion tokens.
2. Streamed chunks but no usage: the prompt plus one token per chunk.
3. The model server was unreachable, refused the request or failed: zero.
4. The client hung up before any output: the prompt estimate.
5. Anything else (a timeout, an answer without usage): the reservation.

The bucket may go below zero after settling. The tenant then waits until it
has refilled past the next reservation.

### Why

- **Admission needs a number before the answer exists.** Reserving the most
  the answer can cost (`max_tokens`) means a burst of concurrent requests
  cannot overspend before the first ones finish.
- **Charging the estimate would be unfair either way.** Estimates are off by
  tens of percent and `max_tokens` is an upper bound, so the real count (from
  the model server, which has the tokenizer) replaces it.
- **Debt instead of forgiveness.** A client that sets no `max_tokens` and
  gets a 2,000-token answer did use 2,000 tokens of model time. Letting the
  bucket go negative charges it; capping at zero would let large requests
  through for the price of the default reservation.
- **Failures are not the tenant's cost** when nothing was generated (case 3).
  A timeout is different: the model was busy for the whole timeout, so the
  reservation stands.
- **Settling after the response** keeps Redis off the latency the client
  sees, and a settlement failure cannot fail a request the client already
  has. It is logged with the tenant id only.

### Tradeoffs

- **Approximation where usage is missing.** One token per chunk matches
  Ollama today; another server may batch several tokens per chunk. Clients
  that send `stream_options.include_usage` get exact charging.
- **The default reservation is a tuning knob.** Too low and a burst of
  requests without `max_tokens` can overspend before settling; too high and
  small tenants are refused requests they could afford. 512 is a starting
  point to revisit with real traffic.
- **A crash between reserve and settle** (or a bug that raises) leaves the
  reservation charged. That errs on the side of protecting the model.

### Alternatives

- **Clamp `max_tokens` to what the tenant can afford.** Would avoid debt, but
  silently cuts answers short, which clients cannot tell from a model that
  chose to stop. Possible later as an opt-in.
- **Count tokens in the gateway with the model's tokenizer.** Exact before
  the call, but ties the gateway to each model's tokenizer files. Not worth it
  while settlement corrects the estimate.

## 5. Fail closed when Redis is down

### How it works

If Redis cannot be reached (connect or command timeout of 2 s, after
redis-py's default retries), key lookup and reservation raise, and the
client gets 503 with code `auth_unavailable` or `budget_unavailable`. The
model is not called. `/healthz` keeps answering, because it checks no
dependencies (ADR-002).

### Why

Admitting requests while keys cannot be checked would turn a Redis outage
into an open, unmetered gateway, and an attacker who can disrupt Redis could
choose when that happens. For a service whose purpose includes protecting
the model from abuse, unavailable is the safer failure than open. Checked on
the live stack: with the Redis container stopped, a request with a valid key
got 503 and `/healthz` stayed 200; after starting Redis again, requests
succeeded with no gateway restart.

### Tradeoffs

Redis becomes as critical as the model server. In Phase 4, that means Redis
needs a restart policy and, if availability matters, replication. Failing
open for budgets only (still checking keys) is a reasonable choice for a
production service that values availability over cost control; it is not
taken here because a key check without Redis is impossible anyway.

## 6. Keys on by default; `disabled` for local runs

`GATEWAY_AUTH_MODE` defaults to `api_key`, and settings validation refuses to
start without `GATEWAY_REDIS_URL` in that mode. `make run` sets
`GATEWAY_AUTH_MODE=disabled` on its command line, so a laptop run needs no
Redis. The safe default means a forgotten setting produces a gateway that
will not start, not one that is open. The cost is one variable for local
runs outside `make`, which the error message names.

## 7. Telemetry: tenant on spans and metrics, and a rejection counter

### How it works

The chat span and every `gen_ai.*` metric point carry `gateway.tenant.id`
when keys are on. Requests refused by the budget never reach the model, so
they produce no chat span; `gateway.budget.rejections` counts them, by tenant
and by reason (`rate_limited` or `request_too_large`). The dashboard gains
"Tokens per second, by tenant" and "Budget rejections per second, by
tenant". Admitted responses carry OpenAI's `x-ratelimit-limit-tokens` and
`x-ratelimit-remaining-tokens` headers; refusals carry `Retry-After` where
waiting helps.

### Why

ADR-003 §5 keeps client-controlled values off metrics because each distinct
value is a new time series. Tenant ids are not client-controlled: only an
operator creates them with `gateway-admin`, and their format is restricted
(`[a-z0-9][a-z0-9_-]{0,62}`). That bounds the series, which is ADR-003's
"Revisit when: multi-tenancy arrives" condition. Per-tenant usage is the
number budgets are tuned against, so it belongs on the dashboard.

API keys appear nowhere in telemetry: not as attributes, not in error
messages (`test_keys_are_stored_only_as_hashes_and_never_echoed`).

## 8. Redis 8 with append-only persistence, internal only

### How it works

`redis:8.8.6-alpine` in compose, with `--appendonly yes --appendfsync
everysec` and a named volume. No published port, no password. The gateway
waits for its health check before starting.

### Why

- **AOF** so tenants and keys survive a restart (confirmed: `list` after
  restarting the Redis container shows the same tenants). `everysec` can lose
  up to a second of writes in a crash, which for buckets means a second of
  spending forgotten; `always` costs a disk flush per write for no real gain
  here.
- **No password, no port** because nothing outside the compose network can
  reach it. That is acceptable on a laptop and is the first thing to change
  anywhere else: a password or ACL user in `GATEWAY_REDIS_URL` (which is why
  `.env.example` marks that value as a secret), TLS (`rediss://`), and in
  Phase 4 a network policy allowing only the gateway.
- **Redis vs Valkey.** Redis 8 is available under AGPLv3 as well as Redis's
  source-available licences; Valkey is the Linux Foundation fork under BSD.
  For a local project the licence makes no practical difference and the
  official Redis image is the familiar default. Valkey is a drop-in
  replacement (same protocol, same Lua) if it ever matters.

## Not done yet, on purpose

- **Per-key budgets.** Budgets are per tenant; all of a tenant's keys share
  one bucket. Per-key limits are a small change if a tenant ever needs to
  isolate its own clients.
- **Redis spans.** Redis calls are not traced. They are sub-millisecond and
  would add four spans to every trace; add the redis instrumentation if
  Redis latency ever becomes a question.
- **Readiness endpoint.** A `/readyz` that checks Redis and the model server
  belongs with Phase 4's Kubernetes probes.

## Consequences

- Every chat request needs a key on the local stack. The walkthrough shows
  how to create one; the k6 load test (step 8) will create its own tenant
  with a budget large enough not to throttle the test.
- Redis is a hard dependency of the gateway in `api_key` mode.
- Phase 3's "denial of wallet" attacks now have a budget to burn, and a
  counter that shows when one is being burned.

## How this is checked

- `services/gateway/tests/test_budgets.py`: 401 cases (missing, malformed,
  unknown, revoked keys) before body validation; charging and the tenant
  label; keys never stored or echoed; 429 with `Retry-After`; refill over
  time; the too-large case; every settlement rule; debt; fail-closed with
  Redis down; the admin CLI round trip.
- `services/gateway/tests/test_config.py`: `api_key` is the default and
  refuses to start without a Redis URL.
- On the local stack (with a stub model server, since the sandbox cannot
  download a model): 401 without a key, 200 with one and the rate-limit
  headers, one of three concurrent over-budget requests admitted, 429 for a
  request bigger than the burst, Prometheus series for the rejection counter
  and the tenant label, both new dashboard panels returning data, tenants
  surviving a Redis restart, 503 with Redis stopped, and no key in the
  gateway's logs.

## Revisit when

- **A second gateway replica runs** (Phase 4). Nothing should need to change;
  confirm that limits hold across replicas under load.
- **Real traffic shows the default reservation is wrong.** Tune
  `GATEWAY_BUDGET_DEFAULT_COMPLETION_TOKENS`, or make it per tenant.
- **The upstream changes** to one that sends several tokens per chunk.
  Settlement without usage would then undercount (§4).
- **Redis leaves the laptop.** Add a password or ACL user, TLS, and a
  network policy (§8).
- **Tenants are created by anything other than an operator** (self-service
  sign-up). The tenant label on metrics would then be client-controlled, and
  §7's reasoning no longer holds.
