"""A person's send and Compact come before automatic replies, through the
routes: the send registers its pre-flight, stopping every automatic
pre-flight of the chat, before its sweep or any other await; no automatic
turn starts while that pre-flight is open; an automatic reply that has
written nothing is stopped for the send, which then goes ahead; one past its
start row's insert answers 409 ``automatic_busy`` naming it, and so does one
that won't wind down within the bound — never proceeding, never sweeping; and
Compact follows the same rule. Automatic generations here are stand-ins
started on the hub with ``origin="auto"``."""

import asyncio
from typing import Any

import httpx
import pytest
from conftest import as_user, seed_model
from fastapi import FastAPI
from test_cancel import ParkedProbe
from test_hub_origins import Parked
from test_streaming_routes import (
    WAIT_TIMEOUT_S,
    GatedFake,
    get_detail,
    send,
    start_conversation,
)

from bungalow import streamhub, turnrun
from bungalow.streamhub import AUTO, UserFirst, hub

FOR = {"id": "c-planner", "number": 1, "title": "Planner"}


@pytest.fixture
def fake_openai() -> GatedFake:
    fake = GatedFake(models=["test-model"])
    fake.gate.set()  # nothing parks upstream unless a test says so
    return fake


def completions(fake: GatedFake) -> int:
    return sum(1 for r in fake.requests if r.url.path == "/v1/chat/completions")


class SweepSpy:
    """What held the chat when the send's pre-flight sweep ran."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, automatic: Any = None) -> None:
        self.calls: list[tuple[bool, str | None, bool]] = []
        real = turnrun.sweep_back

        async def spied(app: Any, db: Any, conversation_id: str) -> Any:
            self.calls.append(
                (
                    automatic is not None and automatic.is_set(),
                    automatic.reason if automatic is not None else None,
                    hub.user_preflight(conversation_id),
                )
            )
            return await real(app, db, conversation_id)

        # Both pre-flights sweep through it (Compact's by ``swept_notice``).
        monkeypatch.setattr(turnrun, "sweep_back", spied)


def start_automatic(chat: str, parked: Parked) -> streamhub.Generation:
    holder = {"for": FOR, "kind": "answering"}
    return hub.start(chat, parked, origin=AUTO, uid="alice", holder=holder)


async def finish(generation: streamhub.Generation, parked: Parked) -> None:
    parked.release.set()
    assert generation._task is not None
    await asyncio.wait({generation._task}, timeout=WAIT_TIMEOUT_S)


@pytest.mark.parametrize("route", ["send", "compact"])
async def test_the_persons_preflight_stops_an_automatic_one_before_the_sweep(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    automatic = hub.begin_preflight(chat, automatic=True)
    spy = SweepSpy(monkeypatch, automatic)
    try:
        if route == "send":
            response = await send(client, chat, "mine first")
            assert response.status_code == 201, response.text
        else:
            response = await client.post(
                f"/api/conversations/{chat}/compact", json={}, headers=as_user("alice")
            )
            assert response.status_code == 422  # nothing to compact, after the pre-flight
    finally:
        hub.end_preflight(chat, automatic)
    # Stopped as pre-empted (a requeue, not a give-up) with the person's own
    # pre-flight already registered, before the sweep's first await.
    assert spy.calls == [(True, "preempted", True)]
    assert hub._preflights == {}


async def test_no_automatic_turn_starts_while_a_persons_send_is_in_its_preflight(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    probe = ParkedProbe(monkeypatch)
    task = asyncio.create_task(send(client, chat, "typing fast"))
    parked = Parked()
    try:
        await asyncio.wait_for(probe.entered.wait(), WAIT_TIMEOUT_S)
        with pytest.raises(UserFirst):
            start_automatic(chat, parked)
        assert hub.get(chat) is None
    finally:
        probe.release.set()
    response = await task
    assert response.status_code == 201, response.text
    assert response.json()["user_message"]["content"] == "typing fast"


async def test_a_send_stops_an_automatic_reply_that_wrote_nothing_and_goes_ahead(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    parked = Parked()
    automatic = start_automatic(chat, parked)
    await parked.entered.wait()
    response = await send(client, chat, "my own question")
    assert response.status_code == 201, response.text
    assert automatic.cancel_reason == "preempted"
    assert parked.seen_reason == "preempted" and parked.ended == "cancelled"
    detail = await get_detail(client, chat)
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]


@pytest.mark.parametrize("route", ["send", "compact"])
async def test_an_automatic_reply_past_its_insert_answers_automatic_busy(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake, route: str
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    parked = Parked()
    automatic = start_automatic(chat, parked)
    await parked.entered.wait()
    automatic.begin_insert()
    try:
        if route == "send":
            response = await send(client, chat, "not now")
        else:
            response = await client.post(
                f"/api/conversations/{chat}/compact", json={}, headers=as_user("alice")
            )
        assert response.status_code == 409
        assert response.json()["detail"] == {
            "error": "automatic_busy",
            "generation_id": automatic.id,
            "for": {**FOR, "kind": "answering"},
            "work": "answering",
        }
        assert not automatic.cancelled
        assert hub._preflights == {}
        assert completions(fake_openai) == 0
        detail = await get_detail(client, chat)
        assert detail["messages"] == [] and detail["draft"] is None
    finally:
        await finish(automatic, parked)
    assert parked.ended == "done"


async def test_an_automatic_reply_that_wont_wind_down_refuses_and_sweeps_nothing(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(streamhub, "PREEMPT_TIMEOUT_S", 0.05)
    await seed_model(app)
    chat = await start_conversation(client)
    spy = SweepSpy(monkeypatch)
    parked = Parked(stubborn=True)
    automatic = start_automatic(chat, parked)
    await parked.entered.wait()
    try:
        response = await send(client, chat, "too soon")
        assert response.status_code == 409
        assert response.json()["detail"]["error"] == "automatic_busy"
        # The live automatic turn is never swept by the person's pre-flight.
        assert spy.calls == []
        assert completions(fake_openai) == 0
    finally:
        await finish(automatic, parked)


async def test_a_persons_generation_still_answers_already_generating(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    parked = Parked()
    theirs = hub.start(chat, parked, uid="alice")
    await parked.entered.wait()
    try:
        response = await send(client, chat, "second device")
        assert response.status_code == 409
        assert response.json()["detail"] == {"error": "already_generating"}
        assert not theirs.cancelled
    finally:
        await finish(theirs, parked)
