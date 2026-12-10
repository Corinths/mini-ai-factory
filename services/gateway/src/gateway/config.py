"""Gateway configuration, read from environment variables.

Every setting has a `GATEWAY_` prefix (for example `GATEWAY_UPSTREAM_BASE_URL`),
except the one standard OpenTelemetry variable noted below, and all are
documented in `.env.example` at the repo root. Nothing here is a secret:
tenant API keys live in Redis (as hashes), not in settings, and the Redis
URL carries no password on the local stack. If it ever does, it arrives
through the environment like everything else and is never hard-coded.

Why pydantic-settings instead of `os.environ.get(...)` scattered through the
code: the settings are declared once, with types and defaults, and parsed at
startup. A typo such as `GATEWAY_UPSTREAM_TIMEOUT_SECONDS=thirty` fails the
moment the process starts, with an error naming the variable, instead of
surfacing as a confusing failure on the first request.
Rationale: docs/adr/002-gateway-proxies-openai-compatible-upstream.md §4.
"""

from functools import lru_cache
from typing import Literal, Self

from pydantic import Field, HttpUrl, RedisDsn, model_validator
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

    # Who may call the gateway. Rationale: docs/adr/004-tenant-keys-and-token-
    # budgets-in-redis.md.
    #   api_key  (default): every chat request needs `Authorization: Bearer
    #            <key>` with a key issued by `gateway-admin`, and is charged
    #            against that tenant's token budget. Needs GATEWAY_REDIS_URL.
    #   disabled: no key, no budget. For `make run` against a local model,
    #            where there is nothing to protect. `make run` sets it
    #            explicitly.
    # The default is the safe one on purpose: forgetting to configure a
    # deployed gateway leaves it locked (it refuses to start without Redis),
    # not open to anyone who can reach the port.
    auth_mode: Literal["api_key", "disabled"] = "api_key"

    # Where tenant keys and token buckets live, e.g. redis://redis:6379/0.
    # RedisDsn checks the scheme (redis:// or rediss:// for TLS) at startup.
    redis_url: RedisDsn | None = None

    # Tokens reserved for the answer when a request does not set max_tokens.
    # A request's cost is unknown until the model has answered, so the gateway
    # reserves an estimate up front (prompt estimate + this) and settles the
    # difference afterwards. Too low lets one burst of requests overspend
    # before the first ones settle; too high rejects requests a tenant could
    # have afforded. 512 is a typical chat answer's upper end. See budget.py.
    budget_default_completion_tokens: int = Field(default=512, gt=0)

    # The admission queue in front of the model server (admission.py,
    # ADR-006). How many requests may be at the model server at once: set it
    # to the server's own parallelism (OLLAMA_NUM_PARALLEL for Ollama), so the
    # gateway's queue, which is fair between tenants, is the one requests
    # wait in, and Ollama's first-come-first-served one stays empty.
    # 0 turns the queue off: every request goes straight through, as before.
    upstream_max_concurrency: int = Field(default=0, ge=0)

    # Requests allowed to wait at once, over all tenants. One more gets 503
    # right away. Bounds the gateway's memory and open connections under a
    # flood. 0 means "never wait": busy means 503.
    queue_max_depth: int = Field(default=100, ge=0)

    # How long a request may wait for a slot before it gets 503. Below the
    # 120 s upstream timeout, so a request does not spend its whole time
    # budget queueing and then start a model call nobody will wait for.
    queue_timeout_seconds: float = Field(default=60.0, gt=0)

    @model_validator(mode="after")
    def _api_keys_need_redis(self) -> Self:
        # Checked at startup, like every other setting: an api_key gateway
        # with nowhere to look keys up would otherwise start and then turn
        # every request away with 503.
        if self.auth_mode == "api_key" and self.redis_url is None:
            raise ValueError(
                "GATEWAY_REDIS_URL is required when GATEWAY_AUTH_MODE is api_key "
                "(the default); set it, or set GATEWAY_AUTH_MODE=disabled"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Build Settings once per process and reuse it.

    lru_cache turns this into a lazy singleton: the environment is parsed on the
    first call, not at import time, so tests can set environment variables (or
    override this function as a FastAPI dependency) before anything reads it.
    """
    return Settings()
