"""The admission queue (admission.py): slots, fairness, limits, and the route.

The unit tests drive AdmissionQueue directly, holding and releasing slots by
hand so the order in which waiters are served is exact. The route tests send
concurrent requests through the gateway with a fake model server that answers
only when the test lets it, which is how "the model is busy" is staged.
"""

import asyncio
import json
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from gateway.admission import AdmissionQueue, Slot
from gateway.budget import Reservation, tokens_used
from gateway.errors import GatewayError
from gateway.main import app, get_admission
from gateway.schemas import ChatCompletionRequest
from gateway.telemetry import ChatCallTelemetry
from gateway.tenants import Tenant

REQUEST = {"model": "qwen2.5:7b", "messages": [{"role": "user", "content": "hi"}]}
COMPLETION = {
    "id": "c1",
    "object": "chat.completion",
    "created": 1,
    "model": "qwen2.5:7b",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "hello"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
}


async def until(condition: Callable[[], bool]) -> None:
    """Wait (up to 2 s) until `condition` holds: requests take a few loop turns."""
    # Polling is deliberate (ASYNC110): the state belongs to the code under
    # test, which has no event to wait on.
    async with asyncio.timeout(2):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.005)


async def settle() -> None:
    """Let every task that is ready run (waiters wake one loop turn later)."""
    for _ in range(5):
        await asyncio.sleep(0)


# --- The queue on its own ----------------------------------------------------


@pytest.mark.anyio
async def test_zero_slots_means_no_queue() -> None:
    queue = AdmissionQueue(slots=0, max_depth=0, timeout_seconds=1)
    slots = [await queue.acquire("a") for _ in range(10)]
    assert all(waited == 0 for _, waited in slots)
    assert not queue.enabled


@pytest.mark.anyio
async def test_free_slots_admit_at_once_and_release_frees_them() -> None:
    queue = AdmissionQueue(slots=2, max_depth=5, timeout_seconds=1)
    first, waited = await queue.acquire("a")
    second, _ = await queue.acquire("a")
    assert waited == 0
    assert queue.in_use == 2
    first.release()
    first.release()  # A second release is a no-op, not a second free slot.
    assert queue.in_use == 1
    second.release()
    assert queue.in_use == 0


@pytest.mark.anyio
async def test_tenants_take_turns_and_each_line_is_first_in_first_out() -> None:
    # Tenant A floods the queue before B arrives. Served in arrival order, B
    # would wait behind all of A's requests; with turns, B goes second.
    queue = AdmissionQueue(slots=1, max_depth=10, timeout_seconds=5)
    holder, _ = await queue.acquire("a")
    served: list[str] = []

    async def request(tenant: str, name: str) -> None:
        slot, _ = await queue.acquire(tenant)
        served.append(name)
        await settle()
        slot.release()

    tasks = [
        asyncio.create_task(request("a", "a1")),
        asyncio.create_task(request("a", "a2")),
        asyncio.create_task(request("a", "a3")),
    ]
    await settle()
    tasks.append(asyncio.create_task(request("b", "b1")))
    await settle()
    assert queue.depth == 4

    holder.release()
    await asyncio.gather(*tasks)
    assert served == ["a1", "b1", "a2", "a3"]
    assert queue.depth == 0
    assert queue.in_use == 0


@pytest.mark.anyio
async def test_a_full_queue_refuses_at_once_with_503(telemetry: Any) -> None:
    queue = AdmissionQueue(slots=1, max_depth=1, timeout_seconds=5)
    holder, _ = await queue.acquire("t-full")
    waiting = asyncio.create_task(queue.acquire("t-full"))
    await settle()

    with pytest.raises(GatewayError) as caught:
        await queue.acquire("t-full")
    assert caught.value.status_code == 503
    assert caught.value.code == "queue_full"
    assert caught.value.headers == {"Retry-After": "1"}
    [rejection] = telemetry.points("gateway.queue.rejections")
    assert dict(rejection.attributes) == {
        "gateway.tenant.id": "t-full",
        "gateway.queue.rejection_reason": "queue_full",
    }

    holder.release()
    slot, _ = await waiting
    slot.release()


@pytest.mark.anyio
async def test_a_wait_that_times_out_gets_503_and_leaves_the_line(
    telemetry: Any,
) -> None:
    queue = AdmissionQueue(slots=1, max_depth=5, timeout_seconds=0.05)
    holder, _ = await queue.acquire("t-timeout")

    with pytest.raises(GatewayError) as caught:
        await queue.acquire("t-timeout")
    assert caught.value.code == "queue_timeout"
    assert queue.depth == 0
    # The queue depth metric went up and back down: it ends at zero.
    assert telemetry.points("gateway.queue.waiting")[-1].value == 0

    # The slot is not lost: once released, a new request gets it at once.
    holder.release()
    slot, waited = await queue.acquire("t-timeout")
    assert waited == 0
    slot.release()


@pytest.mark.anyio
async def test_a_waiter_that_is_cancelled_leaves_the_line() -> None:
    # What happens when a client hangs up while its request is queued.
    queue = AdmissionQueue(slots=1, max_depth=5, timeout_seconds=5)
    holder, _ = await queue.acquire("a")
    gone = asyncio.create_task(queue.acquire("a"))
    stays = asyncio.create_task(queue.acquire("b"))
    await settle()
    gone.cancel()
    await settle()
    assert queue.depth == 1

    holder.release()
    slot, _ = await stays
    slot.release()
    assert queue.in_use == 0


@pytest.mark.anyio
async def test_a_slot_handed_to_a_waiter_that_just_gave_up_is_passed_on() -> None:
    # The race: the slot is handed over (the waiter's future gets its result)
    # in the same loop turn as the waiter is cancelled. The cancelled waiter
    # must pass the slot on, or it is lost for good.
    queue = AdmissionQueue(slots=1, max_depth=5, timeout_seconds=5)
    holder, _ = await queue.acquire("a")
    unlucky = asyncio.create_task(queue.acquire("a"))
    next_in_line = asyncio.create_task(queue.acquire("b"))
    await settle()

    holder.release()  # Hands the slot to `unlucky`...
    unlucky.cancel()  # ...which is cancelled before it runs again.
    await settle()

    slot, _ = await next_in_line
    assert queue.in_use == 1
    slot.release()
    assert queue.in_use == 0


def test_a_released_placeholder_slot_does_nothing() -> None:
    Slot(None).release()


def test_requests_turned_away_by_the_queue_are_charged_nothing() -> None:
    tenant = Tenant(id="t", tokens_per_minute=1000, burst=1000)
    reservation = Reservation(tenant, prompt_estimate=10, reserved=522, remaining=0)
    for code in ("queue_full", "queue_timeout"):
        call = ChatCallTelemetry(
            ChatCompletionRequest.model_validate(REQUEST),
            provider_name="ollama",
            server_address="upstream.test",
            server_port=80,
        )
        call.end(error_type=code)
        assert tokens_used(reservation, call) == 0


# --- Through the route -------------------------------------------------------


@pytest.fixture
def use_admission() -> Iterator[Callable[[AdmissionQueue], None]]:
    def install(queue: AdmissionQueue) -> None:
        app.dependency_overrides[get_admission] = lambda: queue

    yield install
    app.dependency_overrides.pop(get_admission, None)


@pytest.mark.anyio
async def test_requests_beyond_the_slots_wait_their_turn(
    client: httpx.AsyncClient,
    use_upstream: Any,
    use_admission: Any,
    telemetry: Any,
) -> None:
    gate = asyncio.Event()
    started = 0

    async def busy_model(request: httpx.Request) -> httpx.Response:
        nonlocal started
        started += 1
        await gate.wait()
        return httpx.Response(200, json=COMPLETION)

    use_upstream(busy_model)
    queue = AdmissionQueue(slots=1, max_depth=5, timeout_seconds=5)
    use_admission(queue)

    first = asyncio.create_task(client.post("/v1/chat/completions", json=REQUEST))
    second = asyncio.create_task(client.post("/v1/chat/completions", json=REQUEST))
    try:
        await until(lambda: started == 1 and queue.depth == 1)
        # One request is at the model; the other waits in the gateway's
        # queue, not at the model server.
        await asyncio.sleep(0.05)
        assert started == 1
    finally:
        gate.set()
    responses = await asyncio.gather(first, second)
    assert [r.status_code for r in responses] == [200, 200]
    assert started == 2
    assert queue.in_use == 0

    waits = telemetry.points("gateway.queue.wait.duration")
    assert sum(p.count for p in waits) == 2
    spans = [s for s in telemetry.spans() if s.name == "chat qwen2.5:7b"]
    assert all(s.attributes and "gateway.queue.wait" in s.attributes for s in spans)


@pytest.mark.anyio
async def test_a_full_queue_answers_503_through_the_route(
    client: httpx.AsyncClient,
    use_upstream: Any,
    use_admission: Any,
    telemetry: Any,
) -> None:
    gate = asyncio.Event()

    async def busy_model(request: httpx.Request) -> httpx.Response:
        await gate.wait()
        return httpx.Response(200, json=COMPLETION)

    use_upstream(busy_model)
    queue = AdmissionQueue(slots=1, max_depth=0, timeout_seconds=5)
    use_admission(queue)

    first = asyncio.create_task(client.post("/v1/chat/completions", json=REQUEST))
    try:
        await until(lambda: queue.in_use == 1)
        refused = await client.post("/v1/chat/completions", json=REQUEST)
    finally:
        gate.set()
    assert (await first).status_code == 200

    assert refused.status_code == 503
    assert refused.headers["retry-after"] == "1"
    assert json.loads(refused.content)["error"]["code"] == "queue_full"
    # The refused request is a chat call that ended with that error, so the
    # dashboard's error breakdown shows it.
    errors = [
        dict(p.attributes).get("error.type")
        for p in telemetry.points("gen_ai.client.inference.duration")
    ]
    assert "queue_full" in errors


@pytest.mark.anyio
async def test_a_streamed_answer_holds_its_slot_until_it_ends(
    client: httpx.AsyncClient, use_upstream: Any, use_admission: Any
) -> None:
    def stream(request: httpx.Request) -> httpx.Response:
        body = (
            b'data: {"id":"c1","object":"chat.completion.chunk","created":1,'
            b'"model":"m","choices":[{"index":0,"delta":{"content":"hi"},'
            b'"finish_reason":null}]}\n\ndata: [DONE]\n\n'
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=httpx.ByteStream(body),
        )

    use_upstream(stream)
    queue = AdmissionQueue(slots=1, max_depth=5, timeout_seconds=5)
    use_admission(queue)

    response = await client.post(
        "/v1/chat/completions", json=REQUEST | {"stream": True}
    )
    assert response.status_code == 200
    assert b"[DONE]" in response.content
    assert queue.in_use == 0


@pytest.mark.anyio
async def test_an_upstream_failure_gives_the_slot_back(
    client: httpx.AsyncClient, use_upstream: Any, use_admission: Any
) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    use_upstream(down)
    queue = AdmissionQueue(slots=1, max_depth=5, timeout_seconds=5)
    use_admission(queue)

    for stream in (False, True):
        response = await client.post(
            "/v1/chat/completions", json=REQUEST | {"stream": stream}
        )
        assert response.status_code == 502
        assert queue.in_use == 0
