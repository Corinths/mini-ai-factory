# Container image for the gateway. Built from the repository root, because the
# lockfile (uv.lock) and the workspace definition (pyproject.toml) live there:
#
#   docker build -f services/gateway/Dockerfile -t mini-ai-factory/gateway .
#
# `make up` builds it for you through infra/docker-compose.yml.
#
# Two stages. The first has uv and builds a virtualenv with exactly the
# versions in uv.lock. The second copies only that virtualenv onto a clean
# Python image, so the final image has no uv, no build tools, no tests and no
# source tree, just the installed package and its dependencies.

# Same Python minor version as requires-python and CI. A tag, not a digest:
# readable, and `docker compose build --pull` picks up security patches to
# the base image. Pinning by digest is stricter and is worth doing once
# images are pushed to a registry and deployed (Phase 4).
FROM python:3.12-slim AS build

# uv from PyPI, at the version that wrote uv.lock (lockfile revision 5 needs
# 0.13.13 or later). The official uv image on ghcr.io is the other common
# way to get it; PyPI is used because it is the same index the dependencies
# already come from, so one registry fewer has to be reachable.
RUN pip install --no-cache-dir uv==0.13.13

# UV_COMPILE_BYTECODE: write .pyc files now, so the container starts faster
#   and never needs to write into its own filesystem.
# UV_LINK_MODE=copy: real files in the venv, not links into uv's cache, which
#   does not exist in the final stage.
# UV_PYTHON_DOWNLOADS=never: use this image's Python, never fetch another.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies first, in their own layer. They change far less often than the
# gateway's code, so Docker reuses this layer on most rebuilds. Only the files
# uv needs to resolve them are copied: the workspace root and the gateway's
# pyproject. --frozen: fail rather than update uv.lock. --no-dev: no pytest,
# ruff or pre-commit. --no-install-workspace: the gateway itself comes next.
COPY pyproject.toml uv.lock ./
COPY services/gateway/pyproject.toml services/gateway/pyproject.toml
RUN uv sync --frozen --no-dev --package gateway --no-install-workspace

# Now the gateway itself. --no-editable installs a normal copy into the venv
# instead of a link back to /app/services/gateway, so the venv works on its
# own in the next stage.
COPY services/gateway services/gateway
RUN uv sync --frozen --no-dev --package gateway --no-editable


FROM python:3.12-slim

# Run as an unprivileged user with a fixed id. If the process is ever
# compromised it cannot modify the image's files or install anything, and the
# fixed id lets Kubernetes' runAsNonRoot check verify it (Phase 4).
RUN useradd --system --uid 10001 --no-create-home gateway

COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

USER 10001
EXPOSE 8000

# Docker marks the container unhealthy if /healthz stops answering. Python's
# own urllib, so the image needs no curl.
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"]

# 0.0.0.0: listen on the container's network interface so other containers
# (and the published port) can reach it. Inside a container that is the only
# way in; on a laptop without Docker, `make run` keeps the default 127.0.0.1.
# No --reload: that is for development only.
CMD ["uvicorn", "gateway.main:app", "--host", "0.0.0.0", "--port", "8000"]
