"""Stop names the generation it means (``POST …/cancel`` with
``generation_id``): the one named is cancelled with the reason ``stop``;
another running answers 409 ``stale`` and is left alone; one no longer
running answers ``nothing_to_cancel`` and never stops a pre-flight in its
place. Without an id — no body at all, as older clients send — Stop acts as
it always did, and a stopped pre-flight records ``stop`` (for an automatic
one, a give-up, never the requeue a person's send asks for)."""

import asyncio

import httpx
import pytest
from conftest import as_user, seed_model
from fastapi import FastAPI
from test_hub_origins import Parked
from test_streaming_routes import WAIT_TIMEOUT_S, start_conversation

from bungalow.streamhub import AUTO, Generation, hub


async def stop(
    client: httpx.AsyncClient, chat: str, body: dict | None = None, uid: str = "alice"
) -> httpx.Response:
    if body is None:
        return await client.post(
            f"/api/conversations/{chat}/cancel",
            headers=as_user(uid) | {"Content-Type": "application/json"},
        )
    return await client.post(f"/api/conversations/{chat}/cancel", json=body, headers=as_user(uid))


async def ended(generation: Generation) -> None:
    assert generation._task is not None
    await asyncio.wait({generation._task}, timeout=WAIT_TIMEOUT_S)


@pytest.mark.parametrize("origin", ["user", AUTO])
async def test_a_stop_naming_the_running_generation_cancels_it(
    app: FastAPI, client: httpx.AsyncClient, origin: str
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    parked = Parked()
    generation = hub.start(chat, parked, origin=origin, uid="alice")
    await parked.entered.wait()
    response = await stop(client, chat, {"generation_id": generation.id})
    assert (response.status_code, response.json()) == (200, {"cancelled": True})
    await ended(generation)
    assert parked.seen_reason == "stop" and parked.ended == "cancelled"


async def test_a_stop_naming_another_generation_is_stale_and_leaves_it_running(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    parked = Parked()
    generation = hub.start(chat, parked, origin=AUTO, uid="alice")
    await parked.entered.wait()
    try:
        response = await stop(client, chat, {"generation_id": "f" * 32})
        assert (response.status_code, response.json()) == (409, {"detail": {"error": "stale"}})
        assert not generation.cancelled and generation.cancel_reason is None
    finally:
        parked.release.set()
        await ended(generation)
    assert parked.ended == "done"


async def test_a_stop_naming_a_finished_generation_never_stops_a_preflight(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    parked = Parked()
    generation = hub.start(chat, parked, uid="alice")
    parked.release.set()
    await ended(generation)
    other_device = hub.begin_preflight(chat)
    try:
        response = await stop(client, chat, {"generation_id": generation.id})
        assert (response.status_code, response.json()) == (
            409,
            {"detail": {"error": "nothing_to_cancel"}},
        )
        assert not other_device.is_set()
    finally:
        hub.end_preflight(chat, other_device)


async def test_a_bodyless_stop_acts_as_before_and_marks_a_preflight_stopped(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    automatic = hub.begin_preflight(chat, automatic=True)
    try:
        response = await stop(client, chat)
        assert (response.status_code, response.json()) == (200, {"cancelled": True})
        assert automatic.is_set() and automatic.reason == "stop"
    finally:
        hub.end_preflight(chat, automatic)
    parked = Parked()
    generation = hub.start(chat, parked, uid="alice")
    await parked.entered.wait()
    assert (await stop(client, chat, {})).status_code == 200
    await ended(generation)
    assert parked.seen_reason == "stop"
    response = await stop(client, chat)
    assert response.status_code == 409


@pytest.mark.parametrize(
    "body", [{"generation_id": 7}, {"generation_id": "x" * 65}, {"generation": "x"}]
)
async def test_a_malformed_stop_is_refused(
    app: FastAPI, client: httpx.AsyncClient, body: dict
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    assert (await stop(client, chat, body)).status_code == 422


async def test_another_users_stop_is_404_even_naming_the_generation(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    parked = Parked()
    generation = hub.start(chat, parked, uid="alice")
    await parked.entered.wait()
    try:
        response = await stop(client, chat, {"generation_id": generation.id}, uid="bob")
        assert response.status_code == 404
        assert not generation.cancelled
    finally:
        parked.release.set()
        await ended(generation)
