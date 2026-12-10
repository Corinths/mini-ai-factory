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

Open: when tenants arrive, one tenant's requests must not be visible in
another tenant's view of traces (`docs/ROADMAP.md`, Phase 1 security angle).

## Reporting a vulnerability

TODO: How to report an issue and what response to expect.
