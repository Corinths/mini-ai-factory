"""Gateway configuration, read from environment variables.

Every setting has a `GATEWAY_` prefix (for example `GATEWAY_UPSTREAM_BASE_URL`),
except the one standard OpenTelemetry variable noted below, and all are
documented in `.env.example` at the repo root. Nothing here is a secret
yet; when tenant API keys arrive later in Phase 1, they will be read the same
way and never hard-coded.

Why pydantic-settings instead of `os.environ.get(...)` scattered through the
code: the settings are declared once, with types and defaults, and parsed at
startup. A typo such as `GATEWAY_UPSTREAM_TIMEOUT_SECONDS=thirty` fails the
moment the process starts, with an error naming the variable, instead of
surfacing as a confusing failure on the first request.
Rationale: docs/adr/002-gateway-proxies-openai-compatible-upstream.md §4.
"""

from functools import lru_cache

from pydantic import Field, HttpUrl
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed view of the gateway's environment variables."""

    # env_prefix: field `upstream_base_url` is read from GATEWAY_UPSTREAM_BASE_URL.
    # The prefix keeps this service's variables from colliding with other
    # services' when they share one .env file or one docker-compose file.
    # env_file: values in a local .env are used when the variable is not set in
    # the real environment (real environment wins). .env is gitignored.
    # extra="ignore": .env also holds other services' variables; ignore them.
    model_config = SettingsConfigDict(
        env_prefix="GATEWAY_", env_file=".env", extra="ignore"
    )

    # Base URL of the OpenAI-compatible model server the gateway forwards to.
    # The default is Ollama's OpenAI-compatible API on its standard port. The
    # gateway appends `/chat/completions`, so the value must end in `/v1`.
    # HttpUrl rejects anything that is not an http(s) URL at startup.
    upstream_base_url: HttpUrl = HttpUrl("http://localhost:11434/v1")

    # Seconds to wait for the model server. A CPU-only 7B model can take tens
    # of seconds to finish a long answer, so this is generous; the point is that
    # a hung upstream eventually releases the request instead of holding a
    # connection forever. gt=0 rejects zero and negative values at startup.
    upstream_timeout_seconds: float = Field(default=120.0, gt=0)

    # Seconds to wait for the TCP connection itself, separate from the above.
    # Connecting to a healthy server on the same machine or network takes
    # milliseconds; if it takes seconds, the server is down or unreachable.
    # Without a separate value, a model server whose address silently drops
    # packets would hold each request for the full 120 s before the 502.
    upstream_connect_timeout_seconds: float = Field(default=5.0, gt=0)

    # Which kind of model server the upstream is, recorded on every span and
    # metric as `gen_ai.provider.name` (OpenTelemetry's GenAI conventions
    # require it). The gateway cannot tell from the URL whether it is talking
    # to Ollama or vLLM, so it is told. Lower-case letters, digits, `_` and `.`
    # only, because it becomes a metric label. Change it together with
    # GATEWAY_UPSTREAM_BASE_URL.
    upstream_provider_name: str = Field(default="ollama", pattern=r"^[a-z0-9_.]+$")

    # Where to send traces and metrics: the base URL of an OpenTelemetry
    # Collector's OTLP/HTTP receiver, e.g. http://otel-collector:4318.
    #
    # This one is NOT read from a GATEWAY_ variable. It uses the standard
    # OTEL_EXPORTER_OTLP_ENDPOINT name (validation_alias replaces the prefix),
    # because the OpenTelemetry exporters read that same variable themselves
    # and every OpenTelemetry tool documents it under that name. The gateway
    # reads it only to decide whether to export at all, and to reject a
    # malformed URL at startup instead of on the first export.
    #
    # Unset (the default): telemetry is still recorded in-process but exported
    # nowhere. That keeps `make run` quiet on a laptop with no collector,
    # instead of logging a failed export every few seconds.
    # Rationale: docs/adr/003-telemetry-with-opentelemetry.md §2.
    otel_exporter_otlp_endpoint: HttpUrl | None = Field(
        default=None, validation_alias="OTEL_EXPORTER_OTLP_ENDPOINT"
    )


@lru_cache
def get_settings() -> Settings:
    """Build Settings once per process and reuse it.

    lru_cache turns this into a lazy singleton: the environment is parsed on the
    first call, not at import time, so tests can set environment variables (or
    override this function as a FastAPI dependency) before anything reads it.
    """
    return Settings()
