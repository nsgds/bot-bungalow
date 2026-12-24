"""The hub's origins, ids, reasons and listeners: a generation's id and
origin, a cancel's reason reaching the coroutine and an id naming the one it
means (``Stale`` otherwise), the listeners fired from every point a
generation starts and leaves (a normal end, a crash, a task cancelled before
its first step) and at its first event, pre-flights by origin (a person's
registration stopping the automatic ones, ``start`` refusing an automatic
generation while a person's pre-flight is open), pre-emption of an
automatic generation that has written nothing — and never of one past
``begin_insert`` or of a person's — and a person's generation waiting on
its endpoint."""

import asyncio

import pytest

from bungalow import streamhub
from bungalow.streamhub import (
    AUTO,
    USER,
    AlreadyGenerating,
    Generation,
    Stale,
    StreamHub,
    UserFirst,
)

CID = "conv-1"


class Parked:
    """A generation coroutine parked until released, recording how it ended
    (``cancelled`` with the reason it saw, or ``done``)."""

    def __init__(self, *, stubborn: bool = False) -> None:
        self.release = asyncio.Event()
        self.entered = asyncio.Event()
        self.seen_reason: str | None = None
        self.ended: str | None = None
        self.stubborn = stubborn

    async def __call__(self, generation: Generation) -> None:
        self.entered.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            generation.settle()
            self.seen_reason = generation.cancel_reason
            if self.stubborn:
                # A rollback that takes its time: past any wait's bound.
                await self.release.wait()
            await generation.append({"type": "cancelled"})
            self.ended = "cancelled"
            raise
        await generation.append({"type": "done", "content": "ok"})
        self.ended = "done"


async def settle(hub: StreamHub, generation: Generation) -> None:
    assert generation._task is not None
    await asyncio.wait({generation._task}, timeout=5)
    for _ in range(5):
        await asyncio.sleep(0)


# --- ids and origins ---------------------------------------------------------


async def test_each_generation_has_its_own_id_and_an_origin() -> None:
    hub = StreamHub()
    first, second = Parked(), Parked()
    a = hub.start(CID, first, uid="alice", project_id="p", endpoint_id="ep")
    b = hub.start("conv-2", second, origin=AUTO, holder={"for": {"id": "x"}})
    assert a.id != b.id and len(a.id) == 32
    assert (a.origin, a.uid, a.project_id, a.endpoint_id, a.holder) == (
        USER,
        "alice",
        "p",
        "ep",
        None,
    )
    assert (b.origin, b.holder) == (AUTO, {"for": {"id": "x"}})
    assert hub.generations() == [a, b]
    first.release.set()
    second.release.set()
    await settle(hub, a)
    await settle(hub, b)
    assert hub.generations() == []
    with pytest.raises(ValueError):
        Generation(CID, origin="robot")


# --- cancel: reasons and ids -----------------------------------------------------


@pytest.mark.parametrize("reason", ["stop", "preempted", "project_stop", "request_withdrawn"])
async def test_a_cancel_records_its_reason_before_the_coroutine_sees_it(reason: str) -> None:
    hub = StreamHub()
    parked = Parked()
    generation = hub.start(CID, parked, origin=AUTO)
    await parked.entered.wait()
    assert hub.cancel(CID, reason=reason) is True
    await settle(hub, generation)
    assert parked.seen_reason == reason
    assert generation.cancel_reason == reason
    with pytest.raises(ValueError):
        hub.cancel(CID, reason="because")


async def test_a_cancel_naming_another_generation_is_stale_and_touches_nothing() -> None:
    hub = StreamHub()
    parked = Parked()
    generation = hub.start(CID, parked)
    await parked.entered.wait()
    with pytest.raises(Stale):
        hub.cancel(CID, generation_id="0" * 32)
    assert not generation.cancelled and generation.cancel_reason is None
    assert hub.cancel(CID, generation_id=generation.id) is True
    await settle(hub, generation)
    assert parked.ended == "cancelled"
    # The one named is gone and nothing else runs: nothing to cancel.
    assert hub.cancel(CID, generation_id=generation.id) is False


async def test_wind_down_and_drain_pass_their_reasons() -> None:
    hub = StreamHub()
    deleted, drained = Parked(), Parked()
    a = hub.start(CID, deleted)
    b = hub.start("conv-2", drained, origin=AUTO)
    await deleted.entered.wait()
    await drained.entered.wait()
    assert await hub.wind_down(CID) is True
    await hub.drain()
    assert (deleted.seen_reason, drained.seen_reason) == ("delete", "drain")
    assert (a.cancel_reason, b.cancel_reason) == ("delete", "drain")


# --- listeners ---------------------------------------------------------------------


class Heard:
    def __init__(self, hub: StreamHub) -> None:
        self.log: list[tuple[str, str, bool]] = []
        self.unlisten = hub.listen(
            on_start=lambda g: self.log.append(("start", g.id, hub.generating(g.conversation_id))),
            on_idle=lambda g: self.log.append(("idle", g.id, hub.generating(g.conversation_id))),
            on_first_event=lambda g: self.log.append(("first", g.id, g.first_event)),
        )


async def test_listeners_hear_a_start_its_first_event_and_its_end() -> None:
    hub = StreamHub()
    heard = Heard(hub)
    parked = Parked()
    generation = hub.start(CID, parked)
    await parked.entered.wait()
    generation.mark_first_event()
    generation.mark_first_event()  # once
    parked.release.set()
    await settle(hub, generation)
    # Registered at the start, already out of the registry at the end.
    assert heard.log == [
        ("start", generation.id, True),
        ("first", generation.id, True),
        ("idle", generation.id, False),
    ]


async def test_idle_is_heard_after_a_crash_and_after_a_cancel_before_the_first_step() -> None:
    hub = StreamHub()
    heard = Heard(hub)

    async def crash(generation: Generation) -> None:
        raise RuntimeError("boom")

    crashed = hub.start(CID, crash)
    await settle(hub, crashed)

    async def never(generation: Generation) -> None:
        raise AssertionError("never runs")

    unstarted = hub.start("conv-2", never)
    assert hub.cancel("conv-2") is True  # before the task's first step
    await settle(hub, unstarted)
    assert [(kind, gid) for kind, gid, _ in heard.log] == [
        ("start", crashed.id),
        ("idle", crashed.id),
        ("start", unstarted.id),
        ("idle", unstarted.id),
    ]
    assert not hub.generating("conv-2")


async def test_a_failing_listener_never_breaks_the_hub_and_unlisten_removes_them() -> None:
    hub = StreamHub()

    def broken(generation: Generation) -> None:
        raise RuntimeError("listener bug")

    hub.listen(on_start=broken, on_idle=broken)
    heard = Heard(hub)
    parked = Parked()
    generation = hub.start(CID, parked)
    parked.release.set()
    await settle(hub, generation)
    assert parked.ended == "done"
    assert [kind for kind, _, _ in heard.log] == ["start", "idle"]
    heard.unlisten()
    again = Parked()
    later = hub.start(CID, again)
    again.release.set()
    await settle(hub, later)
    assert [kind for kind, _, _ in heard.log] == ["start", "idle"]


# --- pre-flights by origin -----------------------------------------------------------


async def test_a_persons_preflight_stops_the_automatic_ones_and_only_those() -> None:
    hub = StreamHub()
    automatic = hub.begin_preflight(CID, automatic=True)
    other_device = hub.begin_preflight(CID)
    assert hub.user_preflight(CID)
    mine = hub.begin_user_preflight(CID)
    assert automatic.is_set() and automatic.reason == "preempted"
    assert not other_device.is_set() and not mine.is_set()
    # A later Stop keeps the first reason on the one already stopped.
    assert hub.stop_preflights(CID) is True
    assert (automatic.reason, other_device.reason, mine.reason) == ("preempted", "stop", "stop")
    for stop in (automatic, other_device, mine):
        hub.end_preflight(CID, stop)
    assert hub._preflights == {}
    assert not hub.user_preflight(CID)


async def test_only_automatic_preflights_leaves_a_persons_alone() -> None:
    hub = StreamHub()
    person = hub.begin_preflight(CID)
    assert hub.stop_preflights(CID, automatic_only=True, reason="mode_off") is False
    assert not person.is_set()
    automatic = hub.begin_preflight(CID, automatic=True)
    assert not hub.user_preflight("conv-2")
    assert hub.stop_preflights(CID, automatic_only=True, reason="mode_off") is True
    assert automatic.reason == "mode_off" and not person.is_set()
    hub.end_preflight(CID, person)
    assert not hub.user_preflight(CID)
    assert hub.busy(CID)  # an automatic pre-flight still holds it for the cleanup


async def test_an_automatic_start_waits_for_a_persons_preflight() -> None:
    hub = StreamHub()
    person = hub.begin_preflight(CID)
    parked = Parked()
    with pytest.raises(UserFirst) as refused:
        hub.start(CID, parked, origin=AUTO)
    assert isinstance(refused.value, AlreadyGenerating)
    assert hub.get(CID) is None
    # A person's own start is never held by pre-flights; an automatic one
    # starts beside automatic pre-flights only.
    hub.end_preflight(CID, person)
    hub.begin_preflight(CID, automatic=True)
    generation = hub.start(CID, parked, origin=AUTO)
    parked.release.set()
    await settle(hub, generation)


# --- pre-emption ---------------------------------------------------------------------


async def test_an_automatic_generation_that_wrote_nothing_gives_way() -> None:
    hub = StreamHub()
    parked = Parked()
    generation = hub.start(CID, parked, origin=AUTO)
    await parked.entered.wait()
    assert generation.preemptible
    assert await hub.preempt(CID) is True
    assert parked.seen_reason == "preempted" and parked.ended == "cancelled"
    assert not hub.generating(CID)
    assert await hub.preempt(CID) is True  # nothing holds it


async def test_past_begin_insert_or_a_persons_generation_is_never_preempted() -> None:
    hub = StreamHub()
    inserting = Parked()
    generation = hub.start(CID, inserting, origin=AUTO)
    await inserting.entered.wait()
    generation.begin_insert()
    assert not generation.preemptible
    assert await hub.preempt(CID) is False
    assert not generation.cancelled
    person = Parked()
    theirs = hub.start("conv-2", person)
    assert not theirs.preemptible
    assert await hub.preempt("conv-2") is False
    assert not theirs.cancelled
    inserting.release.set()
    person.release.set()
    await settle(hub, generation)
    await settle(hub, theirs)
    assert (inserting.ended, person.ended) == ("done", "done")


async def test_a_preemption_that_outlasts_its_bound_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(streamhub, "PREEMPT_TIMEOUT_S", 0.05)
    hub = StreamHub()
    parked = Parked(stubborn=True)
    generation = hub.start(CID, parked, origin=AUTO)
    await parked.entered.wait()
    assert await hub.preempt(CID) is False
    assert generation.cancelled and hub.generating(CID)
    parked.release.set()
    await settle(hub, generation)


# --- a person's generation waiting on its endpoint -------------------------------------


async def test_a_persons_generation_waits_on_its_endpoint_until_its_first_event() -> None:
    hub = StreamHub()
    person, automatic = Parked(), Parked()
    mine = hub.start(CID, person, endpoint_id="ep-1")
    hub.start("conv-2", automatic, origin=AUTO, endpoint_id="ep-2")
    assert hub.user_pending_on("ep-1")
    assert not hub.user_pending_on("ep-2")  # automatic ones don't count
    mine.mark_first_event()
    assert not hub.user_pending_on("ep-1")
    person.release.set()
    automatic.release.set()
    for generation in hub.generations():
        await settle(hub, generation)
