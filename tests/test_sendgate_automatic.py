"""The send gate's automatic lane: an automatic waiter is never the aged head
a person's send waits behind, never overtakes a person's waiter — queued or
arriving — even when it fits, and a person waits only until an automatic
send already admitted gives its weight back; among themselves, automatic
waiters get the fair admission and the aged-head rule a person's do."""

import asyncio

import pytest
from test_attachments import wait_until
from test_sendgate import fixed_memory, fixed_upload_cap

from bungalow import sendgate


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> sendgate.SendGate:
    fixed_memory(monkeypatch, 4)
    fixed_upload_cap(monkeypatch, 20)
    monkeypatch.setattr(sendgate, "HEAD_PRIORITY_AFTER_S", 0.1)
    return sendgate.SendGate()


def taker(gate: sendgate.SendGate, order: list[str], name: str, weight: int, **kw: bool):
    async def take() -> None:
        await gate.acquire(weight, **kw)
        order.append(name)

    return asyncio.create_task(take())


async def test_an_aged_automatic_waiter_never_holds_back_a_persons_send(
    gate: sendgate.SendGate,
) -> None:
    budget = gate.budget()
    big, light = budget * 7 // 10, budget // 4
    await gate.acquire(big)
    order: list[str] = []
    heavy_auto = taker(gate, order, "auto", big, automatic=True)
    await asyncio.sleep(0.15)  # the automatic waiter is past the priority age
    person = taker(gate, order, "person", light)
    await asyncio.sleep(0.02)
    # An aged person's head would hold this send back; an automatic one never.
    assert order == ["person"]
    gate.release(light)
    gate.release(big)
    await asyncio.wait_for(heavy_auto, 5)
    assert order == ["person", "auto"]
    await asyncio.wait_for(person, 5)
    gate.release(big)
    assert gate.in_flight == 0


async def test_a_fitting_automatic_send_waits_while_a_person_waits(
    gate: sendgate.SendGate,
) -> None:
    budget = gate.budget()
    big, light = budget * 7 // 10, budget // 10
    await gate.acquire(big)
    order: list[str] = []
    person = taker(gate, order, "person", big)
    await asyncio.sleep(0.02)
    # Fits beside what runs, but a person is queued: it waits (no fast path).
    fitting_auto = taker(gate, order, "auto", light, automatic=True)
    await asyncio.sleep(0.02)
    assert order == []
    # A person's light send arriving now still goes first.
    second_person = taker(gate, order, "second person", light)
    await wait_until(lambda: bool(order))
    assert order == ["second person"]
    gate.release(big)  # the first reply is open: the waiting person goes
    await wait_until(lambda: len(order) == 3)
    assert order == ["second person", "person", "auto"]
    for task in (person, fitting_auto, second_person):
        await asyncio.wait_for(task, 5)
    gate.release(big)
    gate.release(light)
    gate.release(light)
    assert gate.in_flight == 0


async def test_a_person_waits_only_until_the_automatic_send_ahead_gives_its_weight_back(
    gate: sendgate.SendGate,
) -> None:
    budget = gate.budget()
    big = budget * 7 // 10
    assert await gate.acquire(big, automatic=True) == 0.0  # nobody waits: at once
    order: list[str] = []
    person = taker(gate, order, "person", big)
    await asyncio.sleep(0.02)
    assert order == []
    gate.release(big)  # the automatic reply's response is open
    await asyncio.wait_for(person, 5)
    assert order == ["person"]
    gate.release(big)
    assert gate.in_flight == 0


async def test_automatic_waiters_share_fairly_among_themselves(gate: sendgate.SendGate) -> None:
    budget = gate.budget()
    big, light = budget * 7 // 10, budget // 4
    await gate.acquire(big)
    order: list[str] = []
    heavy = taker(gate, order, "heavy", big, automatic=True)
    await asyncio.sleep(0.02)
    early_light = taker(gate, order, "early light", light, automatic=True)
    await asyncio.sleep(0.02)
    assert order == ["early light"]  # fits: goes past the heavy one
    await asyncio.sleep(0.12)  # the heavy one is past the priority age
    late_light = taker(gate, order, "late light", light, automatic=True)
    await asyncio.sleep(0.02)
    assert order == ["early light"]  # the aged head is next among automatic ones
    gate.release(big)
    await asyncio.sleep(0.02)
    assert order == ["early light", "heavy"]
    gate.release(light)
    await asyncio.sleep(0.02)
    assert order == ["early light", "heavy", "late light"]
    for task in (heavy, early_light, late_light):
        await asyncio.wait_for(task, 5)
    gate.release(big)
    gate.release(light)
    assert gate.in_flight == 0


async def test_a_cancelled_automatic_waiter_holds_nothing(gate: sendgate.SendGate) -> None:
    budget = gate.budget()
    await gate.acquire(budget)
    waiting = asyncio.create_task(gate.acquire(budget // 2, automatic=True))
    await asyncio.sleep(0.02)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    gate.release(budget)
    assert gate.in_flight == 0
    assert not gate._waiters
