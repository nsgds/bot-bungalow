"""A Stop scoped to a send: the client names its send or Compact by the
``send_id`` it gave it, so a Stop pressed while no generation id is known
stops that send's generation or pre-flight only — never another device's —
and a Stop that names nothing, with two of the person's pre-flights open, is
``stale`` and stops nothing. The feed's ``turn_started`` carries the id."""

import asyncio
from typing import Any

import httpx
import pytest
from conftest import as_user, seed_model
from fastapi import FastAPI
from feed_fixtures import open_feed
from test_compaction import exchanges
from test_files_upload import new_project
from test_modes import new_chat
from test_streaming_routes import (
    WAIT_TIMEOUT_S,
    GatedFake,
    get_detail,
    send,
    start_conversation,
    wait_for,
)

from bungalow import turnrun
from bungalow.routes import conversations as conversations_module
from bungalow.streamhub import Generation, Preflight, StreamHub, hub


@pytest.fixture
def fake_openai() -> GatedFake:
    return GatedFake(models=["test-model"])


async def cancel(client: httpx.AsyncClient, chat: str, **body: Any) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{chat}/cancel", json=body, headers=as_user("alice")
    )


class ParkedProbes:
    """Holds every send's availability probe until ``release`` is set;
    ``entered`` counts the sends parked there."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered = 0
        self.release = asyncio.Event()
        real = conversations_module.check_availability

        async def parked(*args: Any, **kwargs: Any) -> Any:
            self.entered += 1
            await self.release.wait()
            return await real(*args, **kwargs)

        monkeypatch.setattr(conversations_module, "check_availability", parked)
        monkeypatch.setattr(turnrun, "check_availability", parked)

    async def parked(self, count: int) -> None:
        async def there() -> bool:
            return self.entered >= count

        await asyncio.wait_for(wait_for(there), WAIT_TIMEOUT_S)


async def test_a_stop_naming_one_send_stops_that_preflight_only(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    probes = ParkedProbes(monkeypatch)
    first = asyncio.create_task(send(client, chat, "from the phone", send_id="a"))
    second = asyncio.create_task(send(client, chat, "from the laptop", send_id="b"))
    try:
        await probes.parked(2)
        response = await cancel(client, chat, send_id="a")
        assert response.status_code == 200, response.text
        assert response.json() == {"cancelled": True}
    finally:
        probes.release.set()
    stopped, landed = await first, await second
    assert stopped.json() == {"cancelled": True, "draft": "from the phone"}
    assert landed.status_code == 201, landed.text
    detail = await get_detail(client, chat)
    assert [m["content"] for m in detail["messages"]] == ["from the laptop", "ok"]


async def test_an_unnamed_stop_with_two_preflights_is_stale_and_stops_neither(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    probes = ParkedProbes(monkeypatch)
    first = asyncio.create_task(send(client, chat, "one"))
    second = asyncio.create_task(send(client, chat, "two"))
    try:
        await probes.parked(2)
        response = await cancel(client, chat)
        assert response.status_code == 409
        assert response.json()["detail"] == {"error": "stale"}
    finally:
        probes.release.set()
    answers = [await first, await second]
    # Neither was stopped; the two sends then race for the chat as before.
    assert not any(r.json().get("cancelled") for r in answers)
    assert 201 in [r.status_code for r in answers]


async def test_an_unnamed_stop_with_one_preflight_acts_as_before(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    probes = ParkedProbes(monkeypatch)
    task = asyncio.create_task(send(client, chat, "too soon", send_id="a"))
    try:
        await probes.parked(1)
        assert (await cancel(client, chat)).status_code == 200
    finally:
        probes.release.set()
    assert (await task).json() == {"cancelled": True, "draft": "too soon"}


async def test_a_stop_naming_a_send_stops_its_generation_never_another(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    fake_openai.gate_after = 1
    task = asyncio.create_task(send(client, chat, "long one", send_id="mine"))

    async def running() -> bool:
        generation = hub.get(chat)
        return generation is not None and generation.first_event

    await asyncio.wait_for(wait_for(running), WAIT_TIMEOUT_S)
    assert hub.get(chat).send_id == "mine"
    # Another device's Stop, naming its own send, reaches nothing here.
    other = await cancel(client, chat, send_id="theirs")
    assert other.status_code == 409
    assert other.json()["detail"] == {"error": "nothing_to_cancel"}
    assert not hub.get(chat).cancelled
    response = await cancel(client, chat, send_id="mine")
    assert response.status_code == 200
    fake_openai.gate.set()
    assert (await task).json()["cancelled"] is True
    assert (await cancel(client, chat, send_id="mine")).status_code == 409


async def test_a_compaction_takes_a_send_id_too(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    await exchanges(client, fake_openai, chat, 3)
    probes = ParkedProbes(monkeypatch)
    task = asyncio.create_task(
        client.post(
            f"/api/conversations/{chat}/compact",
            json={"send_id": "c1"},
            headers=as_user("alice"),
        )
    )
    try:
        await probes.parked(1)
        assert (await cancel(client, chat, send_id="other")).status_code == 409
        assert (await cancel(client, chat, send_id="c1")).status_code == 200
    finally:
        probes.release.set()
    assert (await task).json() == {"cancelled": True}


@pytest.mark.parametrize("value", ["x" * 65, 7, ["a"]])
async def test_a_send_id_is_a_short_string(
    app: FastAPI, client: httpx.AsyncClient, value: Any
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    assert (await send(client, chat, "hi", send_id=value)).status_code == 422
    assert (await cancel(client, chat, send_id=value)).status_code == 422
    compact = await client.post(
        f"/api/conversations/{chat}/compact", json={"send_id": value}, headers=as_user("alice")
    )
    assert compact.status_code == 422


async def test_the_feed_says_which_send_started_the_turn(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project = await new_project(client)
    chat = await new_chat(client, project)
    async with open_feed(app) as stream:
        assert (await stream.event())["type"] == "snapshot"
        assert (await send(client, chat, "hello", send_id="s-1")).status_code == 201
        started = await stream.until("turn_started", chat=chat)
        assert started["send_id"] == "s-1"


# --- the hub ------------------------------------------------------------------


def test_stop_preflights_by_send_id_stops_that_one_only() -> None:
    local = StreamHub()
    automatic = local.begin_preflight("c", automatic=True)
    mine = local.begin_user_preflight("c", send_id="a")
    theirs = local.begin_user_preflight("c", send_id="b")
    unnamed = local.begin_user_preflight("c")
    assert local.user_preflights("c") == 3
    assert local.stop_preflights("c", reason="stop", send_id="a") is True
    assert [p.is_set() for p in (mine, theirs, unnamed)] == [True, False, False]
    assert automatic.reason == "preempted"
    assert local.stop_preflights("c", reason="stop", send_id="zzz") is False
    assert isinstance(mine, Preflight) and mine.send_id == "a" and unnamed.send_id is None


def test_a_generation_keeps_its_send_id() -> None:
    assert Generation("c", send_id="a").send_id == "a"
    assert Generation("c").send_id is None
