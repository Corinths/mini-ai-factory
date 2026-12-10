"""Shared test setup for the gateway: a fake model server, an in-process
client, and in-memory telemetry.

pytest loads this file automatically before the test modules in this folder,
and every fixture defined here is available to them by name.

Telemetry in tests
------------------
The gateway records spans and metrics through OpenTelemetry's global
providers (see gateway/telemetry.py). In production, configure_telemetry()
installs providers that export to a collector. Here, the module-level code
below installs providers that keep everything in memory instead, so tests can
read back exactly what the gateway recorded. This must happen once per test
process, before any test runs, because OpenTelemetry allows the global
providers to be set only once; a conftest's module-level code runs at
collection time, which is early enough.
"""

from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import httpx
import pytest
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    InMemoryMetricReader,
)
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from gateway.config import get_settings
from gateway.main import app, get_upstream

# --- In-memory telemetry, installed once for the whole test run -------------

# SimpleSpanProcessor hands each span to the exporter the moment it ends,
# instead of batching in a background thread (which is what production uses).
# Synchronous export means a test can assert on a span right after the request.
_span_exporter = InMemorySpanExporter()
_tracer_provider = TracerProvider()
_tracer_provider.add_span_processor(SimpleSpanProcessor(_span_exporter))

# DELTA temporality: each collect() returns only what was recorded since the
# previous collect(). Production exports CUMULATIVE totals (what Prometheus
# expects), but in tests delta lets each test start from zero: the fixture
# below collects once to discard earlier tests' data.
_metric_reader = InMemoryMetricReader(
    preferred_temporality={
        Counter: AggregationTemporality.DELTA,
        Histogram: AggregationTemporality.DELTA,
    }
)
_meter_provider = MeterProvider(metric_readers=[_metric_reader])

trace.set_tracer_provider(_tracer_provider)
metrics.set_meter_provider(_meter_provider)


class Telemetry:
    """What the gateway recorded during one test."""

    def __init__(self) -> None:
        # Metric points collected so far in this test, as (metric name, point).
        # Each collect() with DELTA temporality drains the reader, so points
        # are kept here and every points() call adds whatever is new.
        self._metric_points: list[tuple[str, Any]] = []

    def spans(self) -> list[ReadableSpan]:
        """Every span ended so far in this test, in the order they ended."""
        return list(_span_exporter.get_finished_spans())

    def span(self, name: str) -> ReadableSpan:
        """The single ended span called `name` (fails if there is not exactly one)."""
        matching = [s for s in self.spans() if s.name == name]
        assert len(matching) == 1, [s.name for s in self.spans()]
        return matching[0]

    def points(self, metric_name: str) -> list[Any]:
        """Data points of one metric recorded since the test started.

        A histogram point has .count, .sum, .bucket_counts and .attributes;
        a counter point has .value and .attributes. Normally one point per
        distinct set of attributes; a metric recorded again after an earlier
        points() call gets a second point for the same attributes.
        """
        data = _metric_reader.get_metrics_data()
        for resource_metrics in data.resource_metrics if data else []:
            for scope_metrics in resource_metrics.scope_metrics:
                for metric in scope_metrics.metrics:
                    for point in metric.data.data_points:
                        self._metric_points.append((metric.name, point))
        return [point for name, point in self._metric_points if name == metric_name]

    def all_metric_points(self) -> list[tuple[str, Any]]:
        """Every (metric name, point) recorded since the test started."""
        self.points("")  # Collect anything new; the filter result is unused.
        return list(self._metric_points)


@pytest.fixture
def telemetry() -> Telemetry:
    """Start the test with no recorded spans and no recorded metrics."""
    _span_exporter.clear()
    _metric_reader.get_metrics_data()  # Discard everything recorded so far.
    return Telemetry()


# --- Settings -------------------------------------------------------------


@pytest.fixture(autouse=True)
def auth_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run every test with API keys off unless the test turns them on.

    The gateway's default is GATEWAY_AUTH_MODE=api_key, which needs Redis.
    Most tests are about proxying and telemetry, not keys, so they run as
    `make run` does, with auth disabled. The key and budget tests
    (test_budgets.py) switch it on explicitly with an in-memory Redis.
    get_settings is cached for the whole process, so the cache is cleared
    around each test to pick up the variable (and to drop it afterwards).
    """
    monkeypatch.setenv("GATEWAY_AUTH_MODE", "disabled")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# --- Fake model server and in-process client --------------------------------

# A fake model server: takes the request the gateway sent, returns the
# response the gateway will receive.
Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def use_upstream() -> Iterator[Callable[[Handler], None]]:
    """Return a function that installs a fake model server for one test.

    Usage inside a test: `use_upstream(handler)`. The fixture is a factory
    rather than a fixed fake so each test states, right where it is read, what
    the upstream does in that scenario.
    """

    def install(handler: Handler) -> None:
        # Same base_url shape as production, so path joining is exercised too.
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://upstream.test/v1"
        )
        app.dependency_overrides[get_upstream] = lambda: client

    yield install
    app.dependency_overrides.clear()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client that calls the gateway in-process (no server, no socket)."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://gateway.test"
    ) as c:
        yield c
