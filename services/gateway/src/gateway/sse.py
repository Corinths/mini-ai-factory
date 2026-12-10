"""Read server-sent events out of a byte stream, without changing the stream.

Why this exists: until now the gateway relayed a streamed answer as raw bytes
and never looked inside. Telemetry needs three facts that only the events
carry: when the first chunk of the answer arrived (time to first chunk), how
long each later chunk took, and the token counts in the final `usage` chunk.
So the relay now hands each piece of bytes to this parser as well as to the
client. The bytes the client receives are still exactly what the upstream
sent; parsing is a side observation, never a rewrite.

The SSE format, as OpenAI-compatible servers emit it:

    data: {"id":"c1","choices":[{"delta":{"content":"Hel"}}]}
    <blank line>
    data: [DONE]
    <blank line>

One event = one or more `data:` lines, ended by a blank line. Lines starting
with `:` are comments (servers use them as keep-alives). The full grammar is
in the WHATWG HTML standard, "Server-sent events"; this parser implements the
part OpenAI-style streams use.

The hard part is that network reads do not line up with events. One read can
hold two events, or half of one, or end between the `\\r` and `\\n` of a line
break. So the parser keeps the unfinished tail of the stream in a buffer and
only parses events once their terminating blank line has arrived.
"""

import json
from typing import Any

# Upper bound on how much unfinished event text the parser will hold. A real
# chunk event is a few hundred bytes; 1 MiB is far beyond any legitimate one.
# Without a bound, an upstream that streams bytes but never sends a blank line
# (a bug, or a hostile server) would grow the buffer until the gateway runs
# out of memory. Past the bound the parser stops observing; the relay to the
# client carries on unaffected, only the telemetry for that request is lost.
MAX_BUFFERED_BYTES = 1024 * 1024


class SSEJSONParser:
    """Incrementally parse a stream of SSE events whose data is JSON.

    Usage: call `feed(chunk)` with each piece of bytes as it arrives; it
    returns the JSON objects of every event completed by that piece (often
    none, sometimes several). The `[DONE]` sentinel, comments, and events whose
    data is not a JSON object are skipped silently: this parser serves
    telemetry, and a telemetry parser must never be the reason a stream fails.
    """

    def __init__(self) -> None:
        self._buffer = b""
        # Set once the buffer limit is exceeded; from then on feed() is a no-op.
        self.gave_up = False

    def feed(self, chunk: bytes) -> list[dict[str, Any]]:
        if self.gave_up:
            return []

        # Normalise line endings first. The SSE spec allows \r\n, \n and \r,
        # and a \r\n can be split across two reads; replacing \r\n before \r
        # in the joined buffer handles every case once the pair is complete.
        # A lone \r at the very end might be the first half of a \r\n, so it
        # stays in the buffer until the next read decides.
        data = self._buffer + chunk
        hold_back = b""
        if data.endswith(b"\r"):
            data, hold_back = data[:-1], b"\r"
        data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")

        # Everything before the last blank line is complete events; the rest
        # is the start of an event still arriving.
        *complete, rest = data.split(b"\n\n")
        self._buffer = rest + hold_back
        if len(self._buffer) > MAX_BUFFERED_BYTES:
            self.gave_up = True
            self._buffer = b""
            return []

        events: list[dict[str, Any]] = []
        for raw_event in complete:
            parsed = _parse_event(raw_event)
            if parsed is not None:
                events.append(parsed)
        return events


def _parse_event(raw_event: bytes) -> dict[str, Any] | None:
    """Return the JSON object one event carries, or None if it carries none."""
    # An event's data is the concatenation of its `data:` lines, joined by
    # newlines. One optional space after the colon is part of the syntax, not
    # the value. Other fields (`event:`, `id:`, `retry:`) and comments (lines
    # starting with `:`) carry nothing telemetry needs.
    data_lines = []
    for line in raw_event.split(b"\n"):
        if line.startswith(b"data:"):
            value = line[len(b"data:") :]
            data_lines.append(value.removeprefix(b" "))
    if not data_lines:
        return None

    data = b"\n".join(data_lines)
    if data == b"[DONE]":
        return None
    try:
        value = json.loads(data)
    except ValueError:
        # Not JSON. json.JSONDecodeError and invalid UTF-8 are both ValueErrors.
        return None
    return value if isinstance(value, dict) else None
