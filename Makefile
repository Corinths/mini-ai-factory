# Shared command interface: you, Claude Code and CI all run these same targets,
# so "passes locally" and "passes in CI" mean the same thing.
#
# Every command goes through `uv run`, which first brings .venv in line with
# uv.lock. There is no virtualenv to activate and nothing to reinstall after a
# pull. Recipe lines must be indented with a tab, not spaces.

# These targets are commands, not files. Without .PHONY, a file named `test`
# in the repo root would make `make test` report "up to date" and do nothing.
.PHONY: setup lint format test run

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
# Walkthrough: docs/walkthroughs/phase-1-gateway.md
run:
	uv run uvicorn gateway.main:app --reload
