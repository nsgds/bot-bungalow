"""StreamHub/Generation unit tests: replay-then-follow subscription, the
one-generation-per-conversation rule, the load-bearing M1 property —
generations are detached tasks, so persistence survives every subscriber
(HTTP client) going away — and the M1.5 cancellation contract (hub-level
cancel, the begin_persist barrier, hub-cancel vs process-shutdown)."""

import asyncio
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from bungalow.streamhub import AlreadyGenerating, Generation, StreamHub, hub

CID = "conv-1"


def content(text: str) -> dict[str, Any]:
    return {"type": "content", "text": text}


DONE = {"type": "done", "content": "ab", "reasoning": None, "finish_reason": "stop"}


async def drain(generation: Generation) -> list[dict[str, Any]]:
    return [event async for event in generation.subscribe()]


# --- Generation --------------------------------------------------------------


async def test_subscribe_replays_buffered_then_follows_live() -> None:
    generation = Generation(CID)
    await generation.append(content("a"))
    await generation.append(content("b"))

    seen: list[dict[str, Any]] = []

    async def consume() -> None:
        async for event in generation.subscribe():
            seen.append(event)

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0)  # let the subscriber replay the buffer
    assert seen == [content("a"), content("b")]

    await generation.append(DONE)
    await generation.finish()
    await consumer
    assert seen == [content("a"), content("b"), DONE]


async def test_multiple_subscribers_each_get_the_full_sequence() -> None:
    generation = Generation(CID)
    await generation.append(content("a"))
    first = asyncio.create_task(drain(generation))
    second = asyncio.create_task(drain(generation))
    await asyncio.sleep(0)
    await generation.append(content("b"))
    await generation.finish()
    assert await first == [content("a"), content("b")]
    assert await second == [content("a"), content("b")]


async def test_subscribe_after_finish_replays_everything_and_ends() -> None:
    generation = Generation(CID)
    await generation.append(content("a"))
    await generation.append(DONE)
    await generation.finish()
    assert await drain(generation) == [content("a"), DONE]


async def test_append_after_finish_raises() -> None:
    generation = Generation(CID)
    await generation.finish()
    with pytest.raises(RuntimeError):
        await generation.append(content("late"))


async def test_finish_is_idempotent() -> None:
    generation = Generation(CID)
    await generation.finish()
    await generation.finish()
    assert generation.done


async def test_started_is_monotonic_clock() -> None:
    generation = Generation(CID)
    assert generation.started <= time.monotonic()


async def test_started_at_is_aware_utc_wall_clock() -> None:
    # The server-anchored generating_since: a reattaching device must be able
    # to compute true elapsed time from it.
    before = datetime.now(UTC)
    generation = Generation(CID)
    assert generation.started_at.tzinfo is UTC
    assert before <= generation.started_at <= datetime.now(UTC)


async def test_cancelling_a_subscriber_leaves_the_generation_alone() -> None:
    generation = Generation(CID)
    consumer = asyncio.create_task(drain(generation))
    await asyncio.sleep(0)
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    await generation.append(content("a"))
    await generation.finish()
    assert generation.events == [content("a")]


# --- StreamHub ---------------------------------------------------------------


async def test_start_runs_factory_coroutine_with_the_generation() -> None:
    streamhub = StreamHub()

    async def generate(generation: Generation) -> None:
        await generation.append(content("hello"))
        await generation.append(DONE)

    generation = streamhub.start(CID, generate)
    assert generation.conversation_id == CID
    assert await drain(generation) == [content("hello"), DONE]
    assert generation.done  # the hub finished it; the coroutine never did


async def test_one_generation_per_conversation() -> None:
    streamhub = StreamHub()
    release = asyncio.Event()

    async def generate(generation: Generation) -> None:
        await release.wait()

    first = streamhub.start(CID, generate)
    with pytest.raises(AlreadyGenerating) as exc:
        streamhub.start(CID, generate)
    assert exc.value.conversation_id == CID
    # A different conversation is unaffected.
    other = streamhub.start("conv-2", generate)
    assert streamhub.get("conv-2") is other

    release.set()
    await drain(first)
    await drain(other)
    # Completed and deregistered: a new send may start.
    assert streamhub.get(CID) is None
    await drain(streamhub.start(CID, generate))


async def test_get_answers_in_flight_status() -> None:
    streamhub = StreamHub()
    release = asyncio.Event()

    async def generate(generation: Generation) -> None:
        await release.wait()

    assert streamhub.get(CID) is None
    generation = streamhub.start(CID, generate)
    assert streamhub.get(CID) is generation
    release.set()
    await drain(generation)
    assert streamhub.get(CID) is None


async def test_generation_survives_subscriber_disconnect() -> None:
    """THE M1 property: the generation task is detached, so a client vanishing
    mid-stream (cancelled subscription) must not stop event production — the
    full response is still buffered and finished for reattach/persistence."""
    streamhub = StreamHub()
    step = asyncio.Event()

    async def generate(generation: Generation) -> None:
        await generation.append(content("a"))
        await step.wait()
        await generation.append(content("b"))
        await generation.append(DONE)

    generation = streamhub.start(CID, generate)
    consumer = asyncio.create_task(drain(generation))
    await asyncio.sleep(0)
    consumer.cancel()  # the browser tab closes
    with pytest.raises(asyncio.CancelledError):
        await consumer

    step.set()
    # Reattach exactly as a reopening client would: full replay, then done.
    assert await drain(generation) == [content("a"), content("b"), DONE]
    assert generation.done


async def test_crashing_coroutine_appends_error_and_finishes() -> None:
    streamhub = StreamHub()

    async def generate(generation: Generation) -> None:
        await generation.append(content("partial"))
        raise RuntimeError("boom (must not leak to subscribers)")

    generation = streamhub.start(CID, generate)
    events = await drain(generation)
    assert events[0] == content("partial")
    assert events[1]["type"] == "error"
    assert events[1]["error"] == "internal"
    assert "boom" not in str(events[1])  # metadata only, even on crashes
    assert generation.done
    assert streamhub.get(CID) is None  # a crash must not wedge the conversation


async def test_module_level_hub_exists() -> None:
    assert isinstance(hub, StreamHub)


# --- cancellation -----------------------------------------------------

CANCELLED = {"type": "cancelled", "draft": "hi"}


class Script:
    """A generation coroutine shaped like the routes layer's: streams
    ``deltas``, pauses at ``gate``, then crosses the persistence barrier and
    lands DONE. Its CancelledError handler follows the hub contract — a user
    Cancel (``generation.cancelled``) rolls back and appends "cancelled";
    anything else re-raises untouched."""

    def __init__(self, deltas: Sequence[dict[str, Any]] = ()) -> None:
        self.deltas = list(deltas)
        self.gate = asyncio.Event()
        self.persist_reached = asyncio.Event()
        self.rolled_back = False

    async def generate(self, generation: Generation) -> None:
        try:
            for delta in self.deltas:
                await generation.append(delta)
            await self.gate.wait()
            generation.begin_persist()
            self.persist_reached.set()
            await asyncio.sleep(0)  # a suspension point mid-persist
            await generation.append(DONE)
        except asyncio.CancelledError:
            if generation.cancelled:
                self.rolled_back = True  # rollback-to-draft stand-in
                await generation.append(CANCELLED)
            raise


async def test_cancel_before_any_events() -> None:
    streamhub = StreamHub()
    script = Script()
    generation = streamhub.start(CID, script.generate)
    await asyncio.sleep(0)  # the coroutine is parked at the gate, nothing emitted

    assert streamhub.cancel(CID) is True
    assert await drain(generation) == [CANCELLED]
    assert script.rolled_back
    assert generation.done
    assert streamhub.get(CID) is None  # a cancel must not wedge the conversation


async def test_cancel_mid_events_subscribers_get_cancelled_then_end() -> None:
    streamhub = StreamHub()
    script = Script(deltas=[content("a"), content("b")])
    generation = streamhub.start(CID, script.generate)
    consumer = asyncio.create_task(drain(generation))
    await asyncio.sleep(0)

    assert streamhub.cancel(CID) is True
    events = await consumer
    # The buffered partial, then the distinct terminal — never "error", and
    # never a generic internal error appended on top by the hub wrapper.
    assert events == [content("a"), content("b"), CANCELLED]
    assert script.rolled_back
    assert streamhub.get(CID) is None


async def test_cancel_after_begin_persist_is_refused() -> None:
    streamhub = StreamHub()
    script = Script(deltas=[content("a")])
    generation = streamhub.start(CID, script.generate)
    await asyncio.sleep(0)
    script.gate.set()
    await script.persist_reached.wait()  # the coroutine crossed the barrier

    assert streamhub.cancel(CID) is False
    assert not generation.cancelled
    # The generation completes untouched and persists its outcome.
    assert await drain(generation) == [content("a"), DONE]
    assert not script.rolled_back
    assert streamhub.get(CID) is None


async def test_double_cancel_second_is_noop() -> None:
    streamhub = StreamHub()
    script = Script()
    generation = streamhub.start(CID, script.generate)
    await asyncio.sleep(0)

    assert streamhub.cancel(CID) is True
    assert streamhub.cancel(CID) is False  # already being cancelled
    assert await drain(generation) == [CANCELLED]
    assert streamhub.cancel(CID) is False  # nothing active any more


async def test_cancel_with_nothing_active_is_false() -> None:
    streamhub = StreamHub()
    assert streamhub.cancel(CID) is False


async def test_cancel_after_done_is_false() -> None:
    streamhub = StreamHub()

    async def generate(generation: Generation) -> None:
        await generation.append(DONE)

    generation = streamhub.start(CID, generate)
    await drain(generation)
    assert streamhub.cancel(CID) is False


async def test_cancel_only_touches_its_conversation() -> None:
    streamhub = StreamHub()
    victim, bystander = Script(), Script(deltas=[content("x")])
    streamhub.start(CID, victim.generate)
    other = streamhub.start("conv-2", bystander.generate)
    await asyncio.sleep(0)

    assert streamhub.cancel(CID) is True
    bystander.gate.set()
    assert await drain(other) == [content("x"), DONE]
    assert not bystander.rolled_back


async def test_external_cancel_is_not_a_hub_cancel() -> None:
    """A task cancelled AROUND the hub (loop teardown — since M1.9 the
    deliberate shutdown path goes through ``drain()``/``cancel()`` instead):
    the coroutine must see ``generation.cancelled`` unset, re-raise untouched
    (no rollback, no "cancelled" event), and the wrapper must still finish +
    deregister without appending the generic internal error."""
    streamhub = StreamHub()
    script = Script(deltas=[content("a")])
    generation = streamhub.start(CID, script.generate)
    await asyncio.sleep(0)

    assert generation._task is not None
    generation._task.cancel()  # the loop shutting down, not a user Cancel
    with pytest.raises(asyncio.CancelledError):
        await generation._task
    assert not script.rolled_back
    assert generation.events == [content("a")]  # no cancelled, no error event
    assert generation.done  # finish() still guaranteed
    assert streamhub.get(CID) is None


async def test_cancel_refused_once_error_outcome_is_settling() -> None:
    """The M1.5 race fix: once the coroutine marks its outcome as settling
    (the failure handlers do this before their rollback awaits), hub.cancel
    refuses — a cancel injected mid-rollback would escape the handler
    (CancelledError is not an Exception) and end the stream with NO terminal
    event, the user message stranded."""
    streamhub = StreamHub()
    proceed = asyncio.Event()
    error = {
        "type": "error",
        "error": "upstream_unreachable",
        "status": None,
        "detail": "endpoint unreachable",
        "draft": "hi",
    }

    async def generate(generation: Generation) -> None:
        generation.settle()  # entering the failure handler
        await proceed.wait()  # parked inside the rollback's awaits
        await generation.append(error)

    generation = streamhub.start(CID, generate)
    await asyncio.sleep(0)
    assert streamhub.cancel(CID) is False  # the route's 409 nothing_to_cancel
    assert not generation.cancelled
    proceed.set()
    assert (await drain(generation))[-1] == error  # the terminal still lands
    assert streamhub.cancel(CID) is False  # and stays refused after it


async def test_begin_persist_implies_settling() -> None:
    # Persistence is a settled outcome: one barrier check in hub.cancel.
    generation = Generation(CID)
    generation.begin_persist()
    assert generation.persisting
    assert generation.settling


async def test_cancel_delivered_during_contended_finish_still_settles() -> None:
    """A task-cancel landing while _run's finally contends the condition lock
    inside finish() must not leak the hub entry — pre-fix, done stayed False
    forever, every subscriber parked, and the conversation answered 409
    already_generating until process restart."""
    streamhub = StreamHub()
    gate = asyncio.Event()

    async def generate(generation: Generation) -> None:
        await generation.append(content("a"))
        await gate.wait()

    generation = streamhub.start(CID, generate)
    consumer = asyncio.create_task(drain(generation))
    await asyncio.sleep(0)
    task = generation._task
    assert task is not None
    await generation._cond.acquire()  # finish() must suspend acquiring this
    gate.set()
    for _ in range(5):
        await asyncio.sleep(0)  # coroutine returns; _run parks inside finish()
    assert streamhub.get(CID) is None  # deregistered synchronously, pre-await
    task.cancel()  # shutdown racing the wind-down, mid-finally
    for _ in range(5):
        await asyncio.sleep(0)
    generation._cond.release()
    # The shielded finish completes anyway: done set, subscribers released.
    assert await asyncio.wait_for(consumer, timeout=1) == [content("a")]
    assert generation.done
    assert streamhub.get(CID) is None


# --- owner-is-gone paths (M1.9: wind_down for delete, drain for shutdown) -----


async def test_wind_down_cancels_and_waits_for_the_rollback() -> None:
    """The delete route's path: a hub cancel — so the rollback
    stand-in runs and subscribers get the "cancelled" terminal — and the call
    returns only once the task is gone."""
    streamhub = StreamHub()
    script = Script(deltas=[content("a")])
    generation = streamhub.start(CID, script.generate)
    await asyncio.sleep(0)

    assert await streamhub.wind_down(CID) is True
    assert script.rolled_back  # user-Cancel semantics, not a bare task kill
    assert generation.events == [content("a"), CANCELLED]
    assert generation.done
    assert streamhub.get(CID) is None


async def test_wind_down_with_nothing_active_is_immediate() -> None:
    streamhub = StreamHub()
    assert await streamhub.wind_down(CID) is True


async def test_wind_down_waits_out_a_settling_outcome_instead_of_cancelling() -> None:
    """Past the settlement barrier the wind-down must not cancel (same
    contract as a user Cancel) — it waits for the outcome to land, so a
    delete's row removal is sequenced after the persist commit."""
    streamhub = StreamHub()
    script = Script(deltas=[content("a")])
    generation = streamhub.start(CID, script.generate)
    await asyncio.sleep(0)
    script.gate.set()
    await script.persist_reached.wait()

    assert await streamhub.wind_down(CID) is True
    assert not generation.cancelled
    assert not script.rolled_back
    assert generation.events == [content("a"), DONE]  # the outcome landed
    assert streamhub.get(CID) is None


async def test_wind_down_timeout_reports_false_and_gives_up_waiting() -> None:
    """A task wedged past the bound (a rollback stuck on a dead DB): the
    wind-down returns False so the caller can proceed — the bound exists so
    a wedged task cannot make its owner undeletable."""
    streamhub = StreamHub()
    wedged = asyncio.Event()

    async def generate(generation: Generation) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await wedged.wait()  # parked well past the wind-down bound
            raise

    generation = streamhub.start(CID, generate)
    await asyncio.sleep(0)
    assert await streamhub.wind_down(CID, timeout=0.01) is False
    assert generation.cancelled  # the cancel was still initiated
    wedged.set()  # let the task die; the hub wrapper still cleans up
    assert generation._task is not None
    await asyncio.wait({generation._task})
    assert streamhub.get(CID) is None


async def test_drain_cancels_every_active_generation_with_rollback() -> None:
    """The shutdown path: every in-flight generation gets the
    user-Cancel rollback semantics, waited for before drain returns."""
    streamhub = StreamHub()
    one, two = Script(), Script(deltas=[content("x")])
    first = streamhub.start(CID, one.generate)
    second = streamhub.start("conv-2", two.generate)
    await asyncio.sleep(0)

    await streamhub.drain()
    assert one.rolled_back and two.rolled_back
    assert first.events[-1] == CANCELLED
    assert second.events[-1] == CANCELLED
    assert first.done and second.done
    assert streamhub.get(CID) is None and streamhub.get("conv-2") is None


async def test_drain_with_nothing_active_is_immediate() -> None:
    await StreamHub().drain()


async def test_cancelled_conversation_can_start_a_new_generation() -> None:
    streamhub = StreamHub()
    first = Script()
    cancelled = streamhub.start(CID, first.generate)
    await asyncio.sleep(0)
    assert streamhub.cancel(CID) is True
    await drain(cancelled)

    second = Script(deltas=[content("fresh")])
    generation = streamhub.start(CID, second.generate)
    second.gate.set()
    assert await drain(generation) == [content("fresh"), DONE]


async def test_a_cancel_before_the_task_first_runs_settles_instead_of_wedging() -> None:
    """``start`` returns before the task's first step; a cancel in that gap
    means ``_run`` never runs, so the hub itself must deregister and end it."""
    local = StreamHub()
    ran: list[bool] = []

    async def body(generation: Generation) -> None:
        ran.append(True)

    generation = local.start("c-unstarted", body)
    assert local.cancel("c-unstarted") is True
    for _ in range(50):
        if generation.done:
            break
        await asyncio.sleep(0.01)
    assert ran == []
    assert generation.done is True
    assert [event["type"] for event in generation.events] == ["cancelled"]
    assert local.get("c-unstarted") is None
    local.start("c-unstarted", body)  # the slot is free again
    await asyncio.sleep(0.01)
    assert ran == [True]
