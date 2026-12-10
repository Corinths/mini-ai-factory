"""A fair admission queue in front of the model server (ADR-006).

The model server can only work on a few requests at once. Ollama runs
`OLLAMA_NUM_PARALLEL` requests together (it batches their tokens through the
model in one pass, which is where its throughput gain comes from) and queues
the rest in arrival order. The gateway puts its own queue in front, with the
same number of slots, for three things Ollama's queue does not do:

1. Fairness between tenants. Ollama serves its queue first come, first
   served, so a tenant that sends 50 requests at once makes everyone else wait
   behind all 50. This queue takes turns between tenants instead: when a slot
   frees up, it goes to the next tenant in rotation that has a request
   waiting, whatever order they arrived in.
2. Visibility. How many requests are waiting, and how long they wait, are
   metrics (`gateway.queue.waiting`, `gateway.queue.wait.duration`). Ollama's
   queue is invisible from outside.
3. A bounded wait. A request that has waited `queue_timeout_seconds`, or that
   arrives when `queue_max_depth` requests are already waiting, gets a 503 at
   once, instead of holding a connection open for minutes. Clients and the
   OpenAI SDKs retry a 503 with backoff.

How it works: `slots` requests may be at the model server at once. A request
that finds a free slot goes straight through. Otherwise it waits on a future
in its tenant's line (a deque). When a request finishes, its slot is handed
directly to the first waiter of the next tenant in the rotation, so a freed
slot is never grabbed by a newcomer ahead of someone already waiting.

Everything here runs on the one asyncio event loop, so no locks are needed:
nothing else can run between two lines without an `await`.

This queue lives in one gateway process. Two replicas (Phase 4) would each
admit `slots` requests; the limit would then need to be divided between them
or kept in Redis.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque

from gateway.errors import GatewayError
from gateway.telemetry import (
    queue_waiting_changed,
    record_queue_rejection,
)

# The tenant key used when API keys are disabled (no tenant). All such
# requests then share one line, which is plain first come, first served.
ANONYMOUS = ""


class Slot:
    """Permission to have one request at the model server.

    release() gives the slot back. It is safe to call more than once, so every
    path that can end a request (the answer finished, the client hung up, an
    error) can call it without tracking whether another path already did.
    """

    def __init__(self, queue: AdmissionQueue | None) -> None:
        self._queue = queue
        self.released = queue is None

    def release(self) -> None:
        if not self.released and self._queue is not None:
            self.released = True
            self._queue._hand_on()


class AdmissionQueue:
    """Up to `slots` requests at once, the rest waiting in per-tenant lines.

    slots: requests allowed at the model server at once. 0 means no limit,
        and then acquire() never waits (the queue is off).
    max_depth: requests allowed to wait at once, over all tenants. One more is
        refused with 503 right away.
    timeout_seconds: how long a request may wait before it is refused with 503.
    """

    def __init__(self, slots: int, max_depth: int, timeout_seconds: float) -> None:
        self.slots = slots
        self.max_depth = max_depth
        self.timeout_seconds = timeout_seconds
        self._free = slots
        # tenant -> that tenant's waiting requests, oldest first.
        self._lines: dict[str, deque[asyncio.Future[None]]] = {}
        # Tenants with someone waiting, in the order they get their next turn.
        self._turns: deque[str] = deque()
        self._depth = 0

    @property
    def enabled(self) -> bool:
        return self.slots > 0

    @property
    def depth(self) -> int:
        """Requests waiting now, over all tenants."""
        return self._depth

    @property
    def in_use(self) -> int:
        """Slots taken now."""
        return self.slots - self._free

    async def acquire(self, tenant_id: str | None) -> tuple[Slot, float]:
        """Wait for a slot. Returns the slot and how long the wait took (s).

        Raises GatewayError (503) if the queue is full or the wait times out.
        If the caller is cancelled while waiting (the client hung up), the
        request leaves its line and the CancelledError propagates.
        """
        if not self.enabled:
            return Slot(None), 0.0
        if self._free > 0:
            # A free slot means nobody is waiting: _hand_on gives a freed slot
            # to a waiter whenever there is one, and only otherwise frees it.
            self._free -= 1
            return Slot(self), 0.0

        tenant = tenant_id or ANONYMOUS
        if self._depth >= self.max_depth:
            record_queue_rejection(tenant_id, "queue_full")
            raise overloaded(
                "The model server is busy and too many requests are waiting; "
                "try again shortly",
                "queue_full",
            )

        started = time.perf_counter()
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        line = self._lines.get(tenant)
        if line is None:
            line = self._lines[tenant] = deque()
            self._turns.append(tenant)
        line.append(waiter)
        self._depth += 1
        queue_waiting_changed(tenant_id, +1)
        try:
            async with asyncio.timeout(self.timeout_seconds):
                await waiter
        except (TimeoutError, asyncio.CancelledError) as exc:
            if waiter.done() and not waiter.cancelled():
                # The slot was handed over in the same instant the wait ended:
                # it is ours, so pass it on rather than lose it.
                Slot(self).release()
            else:
                self._leave(tenant, waiter)
            if isinstance(exc, TimeoutError):
                record_queue_rejection(tenant_id, "queue_timeout")
                raise overloaded(
                    "The model server is busy and the request waited too long; "
                    "try again shortly",
                    "queue_timeout",
                ) from None
            raise
        return Slot(self), time.perf_counter() - started

    def _leave(self, tenant: str, waiter: asyncio.Future[None]) -> None:
        """Take a waiter that gave up out of its line."""
        line = self._lines.get(tenant)
        if line is None or waiter not in line:
            return
        line.remove(waiter)
        self._depth -= 1
        queue_waiting_changed(tenant or None, -1)
        if not line:
            del self._lines[tenant]
            self._turns.remove(tenant)

    def _hand_on(self) -> None:
        """A slot was released: give it to the next tenant's oldest waiter."""
        while self._turns:
            tenant = self._turns.popleft()
            line = self._lines[tenant]
            waiter = line.popleft()
            self._depth -= 1
            queue_waiting_changed(tenant or None, -1)
            if line:
                # Still has requests waiting: back of the rotation.
                self._turns.append(tenant)
            else:
                del self._lines[tenant]
            if not waiter.done():
                waiter.set_result(None)
                return
        self._free += 1


def overloaded(message: str, code: str) -> GatewayError:
    """503 with Retry-After, OpenAI's status for "the engine is overloaded"."""
    return GatewayError(
        503,
        message,
        "server_error",
        code,
        # A hint, not a promise: requests finish every few seconds on a
        # laptop model, so one second is a reasonable first retry. Clients
        # that back off exponentially will space later retries out.
        headers={"Retry-After": "1"},
    )
