"""Tests for gateway settings and the upstream client they configure."""

import pytest
from pydantic import ValidationError

from gateway.config import Settings
from gateway.main import build_upstream_client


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
    assert name.removeprefix("GATEWAY_").lower() in str(excinfo.value)
