"""Tests for gateway settings and the upstream client they configure."""

import pytest
from opentelemetry import trace
from pydantic import ValidationError

from gateway.config import Settings
from gateway.main import build_upstream_client
from gateway.telemetry import configure_telemetry


@pytest.mark.anyio
async def test_connect_timeout_is_separate_from_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GATEWAY_UPSTREAM_TIMEOUT_SECONDS", "90")
    monkeypatch.setenv("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_SECONDS", "3")

    client = build_upstream_client(Settings())
    try:
        assert client.timeout.connect == 3
        assert client.timeout.read == 90
        assert client.timeout.write == 90
        assert client.timeout.pool == 90
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GATEWAY_UPSTREAM_TIMEOUT_SECONDS", "thirty"),
        ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_SECONDS", "0"),
        ("GATEWAY_UPSTREAM_BASE_URL", "not a url"),
        # Becomes a metric label, so spaces and capitals are rejected.
        ("GATEWAY_UPSTREAM_PROVIDER_NAME", "My Ollama"),
        ("OTEL_EXPORTER_OTLP_ENDPOINT", "collector:4318"),
        ("GATEWAY_AUTH_MODE", "open"),
        ("GATEWAY_REDIS_URL", "localhost:6379"),  # No redis:// scheme.
    ],
)
def test_bad_settings_fail_at_startup(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    # A bad value must stop the process when settings are built, naming the
    # field, rather than surfacing on the first request.
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()
    # Pydantic names the variable as it was read: the field name for GATEWAY_
    # settings, the full variable name for the OTEL_ one.
    assert name.removeprefix("GATEWAY_").lower() in str(excinfo.value).lower()


def test_api_keys_are_on_by_default_and_need_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The safe default: with nothing configured, the gateway refuses to start
    # rather than starting open. (conftest.py disables auth for most tests;
    # removing the variable here restores the real default.)
    monkeypatch.delenv("GATEWAY_AUTH_MODE")
    monkeypatch.delenv("GATEWAY_REDIS_URL", raising=False)
    with pytest.raises(ValidationError, match="GATEWAY_REDIS_URL is required"):
        Settings(_env_file=None)  # type: ignore[call-arg]

    monkeypatch.setenv("GATEWAY_REDIS_URL", "redis://localhost:6379/0")
    assert Settings(_env_file=None).auth_mode == "api_key"  # type: ignore[call-arg]


def test_without_an_otlp_endpoint_nothing_is_exported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The default for `make run`: telemetry is recorded in-process but no
    # exporter is installed, so a laptop with no collector sees no export
    # errors. The global provider is left exactly as it was.
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    provider_before = trace.get_tracer_provider()

    shutdown = configure_telemetry(Settings(_env_file=None))  # type: ignore[call-arg]

    assert trace.get_tracer_provider() is provider_before
    shutdown()  # The returned no-op must still be safe to call.
