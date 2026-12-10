# Security

Threat model for mini-ai-factory. Update it whenever a layer adds an asset, an
entry point or a trust boundary.

> Status: skeleton. Every section is TODO.

## Scope

TODO: Which layers and deployments does this cover, and what is explicitly out
of scope?

## Assets

TODO: What is worth protecting, and what goes wrong if each one is leaked,
tampered with or made unavailable?

| Asset | Impact if compromised | Where it lives |
|-------|-----------------------|----------------|
| TODO  | TODO                  | TODO           |

## Attackers

TODO: Who would attack this system, what do they want, and what access do
they start with?

| Attacker | Goal | Starting access |
|----------|------|-----------------|
| TODO     | TODO | TODO            |

## Trust boundaries

TODO: Where does data or control cross from less trusted to more trusted? For
each crossing, what passes through and what enforces the boundary?

| Boundary | What crosses it | Enforced by |
|----------|-----------------|-------------|
| TODO     | TODO            | TODO        |

## Prompt data in telemetry

Implemented in Phase 1 (rationale: [ADR-003](docs/adr/003-telemetry-with-opentelemetry.md)
§5 and §9). These are facts about the code, kept here so the threat model
above can build on them.

- Spans and metrics carry counts, timings, model names, status codes and
  finish reasons. They never carry prompt text, answer text or API keys.
  `test_no_prompt_or_answer_text_in_any_telemetry` fails if they do.
- FastAPI's telemetry log records are switched off, because they would
  include invalid request bodies, which here are prompts.
- A client-chosen model name reaches metric labels only after the model
  server accepted it, so a client cannot create unlimited Prometheus series
  (a denial of service on the monitoring stack).
- Telemetry is off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set.
- The local stack (`infra/docker-compose.yml`) binds every published port to
  127.0.0.1. Grafana there opens read-only without a login, which is only
  acceptable because of that binding and because the data is local test
  traffic. Traces are kept 3 days, metrics 7.

Open: one tenant's requests must not be visible in another tenant's view of
traces (`docs/ROADMAP.md`, Phase 1 security angle). Traces now carry
`gateway.tenant.id` and never prompt text, so nothing sensitive is in them to
leak; but there is no per-tenant view yet. Every Grafana user sees every
tenant's call timings and token counts. Per-tenant views would need Grafana
access control or a query layer that filters by tenant.

## API keys and tenant budgets

Implemented in Phase 1 (rationale:
[ADR-004](docs/adr/004-tenant-keys-and-token-budgets-in-redis.md)). Facts
about the code, for the threat model above to build on.

- API keys are 32 random bytes with a `maf_` prefix. Redis stores only their
  SHA-256 hashes; a key is shown once, by `gateway-admin create-key`, and
  never logged, put in telemetry or echoed in an error.
  `test_keys_are_stored_only_as_hashes_and_never_echoed` checks this.
- `.gitleaks.toml` adds a rule for the key format to the pre-commit hook and
  the CI secret scan.
- Keys are required by default (`GATEWAY_AUTH_MODE=api_key`), and the gateway
  refuses to start without Redis in that mode. Only `make run` turns them
  off.
- Authentication runs before request validation: an anonymous caller gets
  401 whatever it sends.
- If Redis is unreachable, requests get 503: the gateway fails closed rather
  than serving unauthenticated or unmetered requests.
- Token budgets limit how much of the model one tenant can use, which bounds
  the damage of a leaked key or a runaway client to that tenant's budget.
- Known gap, acceptable on a laptop only: the compose Redis has no password
  and no TLS. It publishes no port, so only containers on the compose network
  reach it. Anywhere else it needs a password or ACL user (in
  `GATEWAY_REDIS_URL`, which then becomes a secret), TLS, and a network
  policy allowing only the gateway (Phase 4).
- Known gap: anyone with shell access to the gateway container can create
  keys with `gateway-admin`. That is the intended admin path; it makes host
  access the admin credential.
- The load test (`make loadtest`, ADR-005) runs as a tenant with a budget of
  10 million tokens a minute, so its key is effectively unmetered. Its key is
  passed to k6 as `MAF_KEY` and only placed in request headers; k6's
  `--http-debug=full` would print it, so it is not used. On anything shared,
  revoke the load test key after each run.
- The admission queue (ADR-006) bounds what overload costs the gateway: at
  most `GATEWAY_QUEUE_MAX_DEPTH` (100) requests wait, each for at most
  `GATEWAY_QUEUE_TIMEOUT_SECONDS` (60); past that, requests get 503 at once
  and are charged nothing. Tenants take turns for the model, so a flooding
  tenant mostly delays itself. Known gap: the depth limit is shared, so one
  tenant can fill it and others' new requests get 503 until it drains; a
  per-tenant limit is the fix if that matters.

## Reporting a vulnerability

TODO: How to report an issue and what response to expect.
