"""Traces and metrics for the gateway, with OpenTelemetry.

What gets recorded, per chat completion that reaches the upstream:

- One span, `chat {model}`, covering the whole upstream call (for a streamed
  answer, until the last byte). It sits under the spans FastAPI's built-in
  telemetry creates for the incoming request (the HTTP server span, then a
  `fastapi.endpoint` span for the route function), and above the HTTP client
  span the httpx instrumentation creates for the outgoing call, so one
  trace shows: request arrived -> gateway called the model -> answer finished.
- Histograms: call duration, time to first chunk, time per output chunk, and
  input/output tokens per call. Histograms, not averages, because the Phase 1
  question is p50 versus p99: an average hides the one user who waited 30 s.
- Counters: total input and output tokens. Their rate over time is
  throughput (tokens per second) on the dashboard.

What is never recorded: prompt text, answer text, API keys. Only counts,
timings, model names, status. This is a project rule (`CLAUDE.md`) and a test
(`test_telemetry.py::test_no_prompt_or_answer_text_in_any_telemetry`).

Names follow OpenTelemetry's GenAI semantic conventions (`gen_ai.*`), so any
tool that understands them (Grafana, vendor backends) can read this data
without custom mapping. Those conventions are still at "Development"
stability and moved to their own repository (open-telemetry/
semantic-conventions-genai) in 2026; the constants that ship in the Python
`opentelemetry-semantic-conventions` package already lag behind them. So the
names are written out below, as of December 2026, in one place: when the
conventions change, this file is the only one to edit.
Rationale: docs/adr/003-telemetry-with-opentelemetry.md.

How the pieces are wired (and why it looks like this):

OpenTelemetry has a global tracer provider and a global meter provider. Code
asks for a tracer or meter at import time (below), and gets a proxy that
records nothing until a real provider is installed. `configure_telemetry()`
installs real providers at startup, and the proxies start forwarding to them.
Tests install providers that keep everything in memory (`tests/conftest.py`)
and read it back. Instrumentation libraries (FastAPI, httpx) use the same
globals, so everything ends up in the same traces.
"""

import time
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from importlib.metadata import version
from typing import Any

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import SERVICE_NAME, SERVICE_VERSION, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, Status, StatusCode

from gateway.config import Settings
from gateway.schemas import ChatCompletionRequest, ChatCompletionResponse

# --- Names (OpenTelemetry GenAI semantic conventions, December 2026) --------

# Span and metric attributes.
OPERATION_NAME = "gen_ai.operation.name"
PROVIDER_NAME = "gen_ai.provider.name"
REQUEST_MODEL = "gen_ai.request.model"
REQUEST_MAX_TOKENS = "gen_ai.request.max_tokens"
REQUEST_TEMPERATURE = "gen_ai.request.temperature"
REQUEST_TOP_P = "gen_ai.request.top_p"
RESPONSE_MODEL = "gen_ai.response.model"
RESPONSE_ID = "gen_ai.response.id"
RESPONSE_FINISH_REASONS = "gen_ai.response.finish_reasons"
USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
# The "S105" waiver: Ruff's password check flags any string assigned to a name
# containing "TOKEN". This is an attribute name about LLM tokens, not a secret.
TOKEN_MODALITY = "gen_ai.token.modality"  # noqa: S105
# General (stable) conventions, shared with HTTP and database telemetry.
SERVER_ADDRESS = "server.address"
SERVER_PORT = "server.port"
ERROR_TYPE = "error.type"
# Gateway-specific: whether the client asked for a streamed answer. Not in the
# conventions, hence the `gateway.` namespace; useful because streamed and
# non-streamed calls have different latency profiles and the dashboard
# should not mix them.
STREAM = "gateway.stream"
# Gateway-specific: which tenant made the call (tenants.py). Safe as a metric
# label, unlike most identifiers, because tenants are created by an operator
# with gateway-admin, never by a client, so there are as many values as the
# operator chose to create. Absent when auth is disabled.
TENANT_ID = "gateway.tenant.id"
# Why a request was turned away by its budget: "rate_limited" (try again
# later) or "request_too_large" (it can never fit). See budget.py.
BUDGET_REJECTION_REASON = "gateway.budget.rejection_reason"
# Why a request was turned away by the admission queue (admission.py):
# "queue_full" or "queue_timeout".
QUEUE_REJECTION_REASON = "gateway.queue.rejection_reason"
# Seconds a call waited in the admission queue for a model slot. A span
# attribute, so one slow trace shows how much of its time was queueing.
QUEUE_WAIT = "gateway.queue.wait"

# The only operation this gateway performs today. Embeddings or tool calls
# would add others.
CHAT = "chat"

# --- Histogram bucket boundaries --------------------------------------------
#
# A histogram does not store each value; it counts how many values fell into
# each bucket, and percentiles are estimated from those counts. So the
# boundaries decide how precise p50/p99 can be: a p99 that falls in the
# 30-60 s bucket can only be reported as "somewhere between 30 and 60".
#
# Durations: the GenAI conventions' recommended boundaries (10 ms to 60 s, in
# 1-2.5-5 steps, the same list for all three duration metrics), plus one
# bucket at 120 s. The extra bucket is a
# deliberate deviation: on a laptop CPU, a long answer really does take 60 to
# 120 s (120 s is the gateway's upstream timeout), and without it all of those
# would land in the open-ended "above 60 s" bucket and be indistinguishable.
# Time to first chunk and time per chunk use the same boundaries, as the
# conventions recommend, so the three can be compared on one dashboard.
DURATION_BUCKETS_SECONDS = [
    0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120,
]  # fmt: skip
# Tokens per call: the conventions' recommended powers of four (1 to 64 Mi).
TOKEN_BUCKETS = [
    1, 4, 16, 64, 256, 1024, 4096, 16384, 65536, 262144,
    1048576, 4194304, 16777216, 67108864,
]  # fmt: skip

# --- Tracer, meter and instruments ------------------------------------------
#
# Created once at import. Until configure_telemetry() (or a test) installs a
# real provider, these are proxies that drop everything at almost no cost.
# The instrumentation scope ("gateway" plus its version) is attached to every
# span and metric, so a backend can tell which code produced it.

_SCOPE = "gateway"
_tracer = trace.get_tracer(_SCOPE, version("gateway"))
_meter = metrics.get_meter(_SCOPE, version("gateway"))

_duration = _meter.create_histogram(
    "gen_ai.client.inference.duration",
    unit="s",
    description="Time from sending the request upstream to the end of the answer.",
    explicit_bucket_boundaries_advisory=DURATION_BUCKETS_SECONDS,
)
_time_to_first_chunk = _meter.create_histogram(
    "gen_ai.client.inference.time_to_first_chunk",
    unit="s",
    description="Streamed answers: time from sending the request to the first chunk.",
    explicit_bucket_boundaries_advisory=DURATION_BUCKETS_SECONDS,
)
_time_per_output_chunk = _meter.create_histogram(
    "gen_ai.client.inference.time_per_output_chunk",
    unit="s",
    description="Streamed answers: time between consecutive chunks after the first.",
    explicit_bucket_boundaries_advisory=DURATION_BUCKETS_SECONDS,
)
_input_tokens_per_call = _meter.create_histogram(
    "gen_ai.client.inference.operation.input_tokens",
    unit="{token}",
    description="Input (prompt) tokens per call, for percentiles. Not for totals.",
    explicit_bucket_boundaries_advisory=TOKEN_BUCKETS,
)
_output_tokens_per_call = _meter.create_histogram(
    "gen_ai.client.inference.operation.output_tokens",
    unit="{token}",
    description="Output (generated) tokens per call, for percentiles. Not for totals.",
    explicit_bucket_boundaries_advisory=TOKEN_BUCKETS,
)
_input_tokens_total = _meter.create_counter(
    "gen_ai.client.inference.usage.input_tokens",
    unit="{token}",
    description="Input tokens, summed. Its rate is prompt-processing throughput.",
)
# The admission queue (admission.py, ADR-006). Waiting requests is an
# UpDownCounter: it goes up when a request starts waiting and down when it
# leaves, so its current value is the queue depth, per tenant.
_queue_waiting = _meter.create_up_down_counter(
    "gateway.queue.waiting",
    unit="{request}",
    description="Requests waiting in the admission queue for a model slot",
)
_queue_wait = _meter.create_histogram(
    "gateway.queue.wait.duration",
    unit="s",
    description="Time admitted requests waited for a model slot (0 if none).",
    explicit_bucket_boundaries_advisory=DURATION_BUCKETS_SECONDS,
)
_queue_rejections = _meter.create_counter(
    "gateway.queue.rejections",
    unit="{request}",
    description="Requests turned away with 503 because the admission queue "
    "was full or the wait timed out",
)
_budget_rejections = _meter.create_counter(
    "gateway.budget.rejections",
    unit="{request}",
    description="Requests turned away with 429 because the tenant's token "
    "budget could not cover them",
)
_output_tokens_total = _meter.create_counter(
    "gen_ai.client.inference.usage.output_tokens",
    unit="{token}",
    description="Output tokens, summed. Its rate is generation throughput.",
)


# --- Startup -----------------------------------------------------------------


def configure_telemetry(settings: Settings) -> Callable[[], None]:
    """Install exporting providers if an OTLP endpoint is configured.

    Returns a function to call at shutdown. It flushes whatever is still
    buffered (the last few seconds of spans and metrics) so a clean stop does
    not lose them. When nothing is configured, it returns a no-op.

    The exporters are OTLP over HTTP/protobuf, to an OpenTelemetry Collector.
    They read the endpoint and every other option from the standard
    OTEL_EXPORTER_OTLP_* and OTEL_METRIC_EXPORT_INTERVAL variables, so the
    collector address, headers or export interval can change without a code
    change. Sending to a collector, not straight to Prometheus and Tempo, keeps
    the gateway ignorant of which backends exist; the collector routes.
    """
    if settings.otel_exporter_otlp_endpoint is None:
        return lambda: None

    # The resource describes the process that produced the telemetry. It is
    # attached to every span and metric; `service.name` is how Grafana and
    # Tempo tell the gateway apart from the services added in later phases.
    # Resource.create also merges OTEL_SERVICE_NAME and OTEL_RESOURCE_ATTRIBUTES
    # from the environment, which compose uses to add the deployment name.
    resource = Resource.create(
        {SERVICE_NAME: "gateway", SERVICE_VERSION: version("gateway")}
    )

    tracer_provider = TracerProvider(resource=resource)
    # Batch, not export-per-span: spans are queued in memory and sent in the
    # background every few seconds, so a request never waits on the collector.
    # If the collector is down, the queue fills and new spans are dropped
    # (bounded memory) rather than slowing or failing requests.
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))

    # Metrics are aggregated in memory (histogram bucket counts, counter sums)
    # and the totals are exported on a timer: 60 s by default, shortened in
    # compose with OTEL_METRIC_EXPORT_INTERVAL so the dashboard is not a
    # minute behind. Cumulative totals (the default) are what Prometheus
    # expects.
    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())],
    )

    # Installing the globals switches every proxy (ours above, and the ones the
    # FastAPI and httpx instrumentation hold) to these providers. OpenTelemetry
    # allows this once per process; a second call is ignored with a warning.
    trace.set_tracer_provider(tracer_provider)
    metrics.set_meter_provider(meter_provider)

    def shutdown() -> None:
        tracer_provider.shutdown()
        meter_provider.shutdown()

    return shutdown


# --- Per-call recording --------------------------------------------------------


class ChatCallTelemetry:
    """Records one chat completion call to the upstream: its span and metrics.

    Lifecycle, as used by `main.chat_completions`:

    1. Created once the request is validated and within budget, before it
       waits for a model slot (admission.py). Starts the span and the clock,
       so duration and time to first chunk include any queueing:
       `record_queue_wait()` says how much.
    2. `activate()` around the upstream request, so the httpx client span
       becomes a child of this span.
    3. As the answer arrives: `record_completion()` for a JSON answer, or
       `record_stream_event()` for each parsed SSE event of a streamed one.
    4. `end()` exactly once with the outcome. Calling it again is a no-op,
       which lets the streaming code call it from two places (the relay's
       `finally` and the response's background task) without double counting.

    The span is started explicitly rather than with a `with` block because a
    streamed answer outlives the route function: the route returns the
    StreamingResponse, and the span must stay open until the relay finishes.
    """

    def __init__(
        self,
        request: ChatCompletionRequest,
        *,
        provider_name: str,
        server_address: str,
        server_port: int,
        tenant_id: str | None = None,
    ) -> None:
        self._start = time.perf_counter()
        self._last_chunk_at: float | None = None
        self._ended = False
        self._request_model = request.model
        self._response_model: str | None = None
        self._finish_reasons: list[str] = []
        self._input_tokens: int | None = None
        self._output_tokens: int | None = None
        self._output_chunks = 0
        self._error_type: str | None = None

        # Attributes every metric data point from this call carries. Kept to
        # values with a small, fixed set of possibilities: each distinct
        # combination becomes a separate time series in Prometheus, and an
        # attribute a client controls freely would let one client create
        # millions of them. The client-chosen model name is therefore added
        # only once the upstream has accepted it (see end()).
        self._metric_attributes: dict[str, Any] = {
            OPERATION_NAME: CHAT,
            PROVIDER_NAME: provider_name,
            SERVER_ADDRESS: server_address,
            SERVER_PORT: server_port,
            STREAM: request.stream,
        }
        if tenant_id is not None:
            self._metric_attributes[TENANT_ID] = tenant_id

        # The span can carry more detail than metrics, because each span is
        # one record, not a time series: cardinality is not a concern here.
        # Request parameters are recorded (they explain latency: max_tokens
        # caps generation time), the messages never are.
        span_attributes: dict[str, Any] = {
            **self._metric_attributes,
            REQUEST_MODEL: request.model,
        }
        optional = {
            REQUEST_MAX_TOKENS: request.max_tokens,
            REQUEST_TEMPERATURE: request.temperature,
            REQUEST_TOP_P: request.top_p,
        }
        span_attributes |= {k: v for k, v in optional.items() if v is not None}

        # Span name per the conventions: "{operation} {model}". Kind CLIENT:
        # from this span's point of view the gateway is a client of the model
        # server. It nests under the current span, which during a request is
        # the `fastapi.endpoint` span from FastAPI's built-in telemetry.
        self._span = _tracer.start_span(
            f"{CHAT} {request.model}", kind=SpanKind.CLIENT, attributes=span_attributes
        )

    def activate(self) -> AbstractContextManager[trace.Span]:
        """Make this call's span the current span inside a `with` block.

        Anything that starts a span inside the block, here the httpx client
        instrumentation, makes it a child of this one. `end_on_exit=False`
        because leaving the block is not the end of the call.
        """
        return trace.use_span(self._span, end_on_exit=False)

    def record_queue_wait(self, seconds: float) -> None:
        """How long the call waited for a model slot (admission.py).

        The call's clock started before the wait, so its duration and time to
        first chunk include queueing: they are what the client experienced.
        This attribute and the queue wait histogram say how much of that was
        waiting rather than generating.
        """
        self._span.set_attribute(QUEUE_WAIT, seconds)
        tenant = self._metric_attributes.get(TENANT_ID)
        _queue_wait.record(seconds, _tenant_attributes(tenant))

    def record_completion(self, completion: ChatCompletionResponse) -> None:
        """Take what telemetry needs from a non-streamed answer."""
        self._response_model = completion.model
        self._span.set_attribute(RESPONSE_ID, completion.id)
        self._add_finish_reasons(completion.choices)
        if completion.usage is not None:
            self._input_tokens = completion.usage.prompt_tokens
            self._output_tokens = completion.usage.completion_tokens

    def record_stream_event(self, event: dict[str, Any]) -> None:
        """Take what telemetry needs from one parsed SSE event.

        Timing: an event counts as a chunk of the answer only if it carries
        new, non-empty output (see `_carries_output`). That is the
        conventions' definition, and it matters in practice: servers open a
        stream with a role-only event (`{"role": "assistant", "content": ""}`)
        and close it with an empty one that only carries `finish_reason`.
        Timing those would make time to first chunk look faster than any
        user experienced it, and add a fake near-zero "chunk" at the end.
        The first real chunk gives time to first chunk; each later one gives
        the time since the previous chunk. With Ollama each chunk is usually
        one token, so this is effectively time per output token, the "decode
        speed" that, with time to first chunk, describes inference latency.

        Values are read defensively (`.get`, type checks): the events were not
        validated, and malformed telemetry input must never break the stream.
        """
        choices = event.get("choices")
        if not isinstance(choices, list):
            choices = []
        # Finish reasons come on the closing event, which is not a chunk, so
        # they are read from every event, not only from timed ones.
        self._add_finish_reasons(choices)
        if any(_carries_output(choice) for choice in choices):
            now = time.perf_counter()
            if self._last_chunk_at is None:
                _time_to_first_chunk.record(now - self._start, self._metric_attributes)
            else:
                _time_per_output_chunk.record(
                    now - self._last_chunk_at, self._metric_attributes
                )
            self._last_chunk_at = now
            self._output_chunks += 1

        model = event.get("model")
        if isinstance(model, str):
            self._response_model = model
        usage = event.get("usage")
        if isinstance(usage, dict):
            prompt_tokens = usage.get("prompt_tokens")
            completion_tokens = usage.get("completion_tokens")
            if isinstance(prompt_tokens, int):
                self._input_tokens = prompt_tokens
            if isinstance(completion_tokens, int):
                self._output_tokens = completion_tokens

    def end(self, error_type: str | None = None) -> None:
        """Finish the call: record the duration and tokens, end the span.

        `error_type` is None on success, otherwise a short fixed code (the
        same `type` the client sees in the error body, e.g. "upstream_timeout",
        or "client_disconnected"). It becomes the `error.type` attribute, the
        conventions' way of splitting success from each kind of failure in one
        metric, so a dashboard can show an error rate by cause.
        """
        if self._ended:
            return
        self._ended = True
        self._error_type = error_type

        attributes = dict(self._metric_attributes)
        if error_type is None or self._response_model is not None:
            # The upstream answered, so the model name is one it has: safe to
            # use as a metric label (see the cardinality note in __init__).
            attributes[REQUEST_MODEL] = self._request_model
        if self._response_model is not None:
            attributes[RESPONSE_MODEL] = self._response_model
            self._span.set_attribute(RESPONSE_MODEL, self._response_model)
        if error_type is not None:
            attributes[ERROR_TYPE] = error_type
            self._span.set_attribute(ERROR_TYPE, error_type)
            # The description is the fixed error code, never an exception
            # message: messages from the upstream can quote the request.
            self._span.set_status(Status(StatusCode.ERROR, error_type))

        _duration.record(time.perf_counter() - self._start, attributes)

        if self._finish_reasons:
            self._span.set_attribute(RESPONSE_FINISH_REASONS, self._finish_reasons)
        # Token metrics carry the modality the conventions ask for; this
        # gateway only handles text.
        token_attributes = attributes | {TOKEN_MODALITY: "text"}
        if self._input_tokens is not None:
            self._span.set_attribute(USAGE_INPUT_TOKENS, self._input_tokens)
            _input_tokens_per_call.record(self._input_tokens, attributes)
            _input_tokens_total.add(self._input_tokens, token_attributes)
        if self._output_tokens is not None:
            self._span.set_attribute(USAGE_OUTPUT_TOKENS, self._output_tokens)
            _output_tokens_per_call.record(self._output_tokens, attributes)
            _output_tokens_total.add(self._output_tokens, token_attributes)

        self._span.end()

    # Read-only views of what was observed, for the budget settlement that runs
    # after the call has ended (budget.tokens_used). Telemetry and budgets need
    # the same facts about a call, so they are collected once, here.

    @property
    def input_tokens(self) -> int | None:
        """Prompt tokens the upstream reported, if it reported usage."""
        return self._input_tokens

    @property
    def output_tokens(self) -> int | None:
        """Answer tokens the upstream reported, if it reported usage."""
        return self._output_tokens

    @property
    def output_chunks(self) -> int:
        """Streamed events that carried output (0 for a non-streamed call)."""
        return self._output_chunks

    @property
    def error_type(self) -> str | None:
        """The outcome end() was called with: None for success."""
        return self._error_type

    def _add_finish_reasons(self, choices: Iterable[object]) -> None:
        for choice in choices:
            if isinstance(choice, dict):
                reason = choice.get("finish_reason")
                if isinstance(reason, str):
                    self._finish_reasons.append(reason)


# Fields of a streamed `delta` that hold output, per the conventions' chunk
# definition: text, a refusal, reasoning (Ollama and vLLM name it
# `reasoning_content` or `reasoning`), or tool calls. Anything else (role,
# empty strings, finish_reason, usage) is bookkeeping, not output.
_OUTPUT_TEXT_FIELDS = ("content", "refusal", "reasoning_content", "reasoning")


def _carries_output(choice: object) -> bool:
    """True if one streamed choice carries new, non-empty output."""
    if not isinstance(choice, dict):
        return False
    delta = choice.get("delta")
    if not isinstance(delta, dict):
        return False
    if any(isinstance(delta.get(f), str) and delta.get(f) for f in _OUTPUT_TEXT_FIELDS):
        return True
    tool_calls = delta.get("tool_calls")
    return isinstance(tool_calls, list) and bool(tool_calls)


def record_budget_rejection(tenant_id: str, reason: str) -> None:
    """Count one request refused by a tenant's token budget (budget.py).

    Rejected requests never become chat calls (the model is not called), so
    they appear in no gen_ai metric; this counter is where the dashboard sees
    them. Attributes: the tenant and the reason, both bounded sets.
    """
    _budget_rejections.add(1, {TENANT_ID: tenant_id, BUDGET_REJECTION_REASON: reason})


def _tenant_attributes(tenant_id: str | None) -> dict[str, str]:
    return {TENANT_ID: tenant_id} if tenant_id else {}


def queue_waiting_changed(tenant_id: str | None, delta: int) -> None:
    """A request started (+1) or stopped (-1) waiting in the admission queue."""
    _queue_waiting.add(delta, _tenant_attributes(tenant_id))


def record_queue_rejection(tenant_id: str | None, reason: str) -> None:
    """Count one request refused by the admission queue (admission.py)."""
    _queue_rejections.add(
        1, {**_tenant_attributes(tenant_id), QUEUE_REJECTION_REASON: reason}
    )
