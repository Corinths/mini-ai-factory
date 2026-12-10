"""Tests for the incremental SSE parser that feeds streaming telemetry.

The parser's job is easy when every network read holds exactly one event. The
tests below are about the cases where it does not, because real sockets split
data wherever they like.
"""

import pytest

from gateway.sse import MAX_BUFFERED_BYTES, SSEJSONParser

EVENT_A = b'data: {"n": 1}\n\n'
EVENT_B = b'data: {"n": 2}\n\n'


def test_one_read_with_several_events() -> None:
    parser = SSEJSONParser()
    assert parser.feed(EVENT_A + EVENT_B) == [{"n": 1}, {"n": 2}]


@pytest.mark.parametrize("split_at", range(1, len(EVENT_A + EVENT_B)))
def test_events_split_across_reads_at_any_byte(split_at: int) -> None:
    # Every possible split point, including inside the JSON and between the
    # two newlines that end an event. The result must not depend on where the
    # network happened to cut the data.
    data = EVENT_A + EVENT_B
    parser = SSEJSONParser()
    events = parser.feed(data[:split_at]) + parser.feed(data[split_at:])
    assert events == [{"n": 1}, {"n": 2}]


@pytest.mark.parametrize("split_at", range(1, 24))
def test_crlf_line_endings_even_when_split(split_at: int) -> None:
    # \r\n is valid SSE; a split between \r and \n must not create a phantom
    # blank line (which would end an event early).
    data = b'data: {"n": 1}\r\n\r\ndata: {"n": 2}\r\n\r\n'
    parser = SSEJSONParser()
    events = parser.feed(data[:split_at]) + parser.feed(data[split_at:])
    assert events == [{"n": 1}, {"n": 2}]


def test_skips_done_comments_and_non_json() -> None:
    parser = SSEJSONParser()
    data = b": keep-alive\n\n" + b"data: not json\n\n" + b"data: [DONE]\n\n" + EVENT_A
    assert parser.feed(data) == [{"n": 1}]


def test_multi_line_data_is_joined() -> None:
    parser = SSEJSONParser()
    assert parser.feed(b'data: {"n":\ndata: 3}\n\n') == [{"n": 3}]


def test_stops_observing_instead_of_buffering_without_limit() -> None:
    # An upstream that never ends an event must not make the gateway buffer
    # forever. Past the limit the parser gives up (telemetry for this one
    # stream is lost; the stream itself is unaffected).
    parser = SSEJSONParser()
    assert parser.feed(b"data: " + b"x" * MAX_BUFFERED_BYTES) == []
    assert parser.gave_up
    assert parser.feed(EVENT_A) == []
