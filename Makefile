# Shared command interface: you, Claude Code and CI all run these same targets,
# so "passes locally" and "passes in CI" mean the same thing.
#
# Every command goes through `uv run`, which first brings .venv in line with
# uv.lock. There is no virtualenv to activate and nothing to reinstall after a
# pull. Recipe lines must be indented with a tab, not spaces.

# These targets are commands, not files. Without .PHONY, a file named `test`
# in the repo root would make `make test` report "up to date" and do nothing.
.PHONY: setup lint format test run up down logs clean-data admin

# Install all workspace members and dev tools into .venv, then install the git
# pre-commit hook (.pre-commit-config.yaml). --install-hooks builds the hook
# environments now, so the first commit isn't slowed by a one-time gitleaks build.
setup:
	uv sync
	uv run pre-commit install --install-hooks

# Check-only: reports problems without changing files. This is what CI runs.
lint:
	uv run ruff check .
	uv run ruff format --check .

# Local counterpart to `lint`: applies safe autofixes and formatting in place.
format:
	uv run ruff check --fix .
	uv run ruff format .

test:
	uv run pytest

# Run the gateway locally on http://127.0.0.1:8000 (API docs at /docs).
# Expects Ollama on localhost:11434 unless GATEWAY_UPSTREAM_BASE_URL says
# otherwise (see .env.example). --reload restarts the server when a file is
# saved; it is for development only, never for a deployed service.
# GATEWAY_AUTH_MODE=disabled: no API keys or budgets, so no Redis is needed on
# the laptop. The gateway's own default is api_key (ADR-004); `make up` runs
# it that way. A variable set on the command line wins over .env.
# Walkthrough: docs/walkthroughs/phase-1-gateway.md
run:
	GATEWAY_AUTH_MODE=disabled uv run uvicorn gateway.main:app --reload

# --- Local stack (infra/docker-compose.yml) ---------------------------------
# Needs Docker with Compose v2. Walkthrough: docs/walkthroughs/phase-1-telemetry.md
COMPOSE = docker compose -f infra/docker-compose.yml

# Build the gateway image and start the model, the gateway and the telemetry
# stack in the background. --build: rebuild the gateway image if its code
# changed. --wait would block on the model download, so it is not used; the
# model downloads in the background (follow it with `make logs`).
up:
	$(COMPOSE) up -d --build
	@echo ""
	@echo "Gateway:    http://localhost:8000/docs"
	@echo "Grafana:    http://localhost:3000  (dashboard: mini-ai-factory > Gateway)"
	@echo "Prometheus: http://localhost:9090"
	@echo "First run downloads the model in the background: make logs"

# Stop and remove the containers. Named volumes (downloaded models, tenants
# and API keys, stored metrics and traces, Grafana state) are kept.
down:
	$(COMPOSE) down

# Follow the logs of every service (Ctrl-C to stop following).
logs:
	$(COMPOSE) logs -f

# Stop everything AND delete the named volumes: models will download again,
# tenants and API keys are gone (create them again with `make admin`), and so
# are all stored metrics and traces. For a clean slate only.
clean-data:
	$(COMPOSE) down -v

# Manage tenants and API keys on the running stack, e.g.
#   make admin ARGS="set-tenant demo --tokens-per-minute 20000"
#   make admin ARGS="create-key demo"
# Runs gateway-admin inside the gateway container, which already has
# GATEWAY_REDIS_URL. Walkthrough: docs/walkthroughs/phase-1-budgets.md
admin:
	$(COMPOSE) exec gateway gateway-admin $(ARGS)
