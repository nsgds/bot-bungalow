"""What became of a send whose answer never arrived: the state a page can ask
for by the id it gave the send, a repeat of that id refused, the first
message of a new chat kept as its draft, and the uploads a stopped or failed
turn hands back."""

import asyncio

import httpx
import pytest
from conftest import as_user, seed_model
from fastapi import FastAPI
from test_attachments import png_bytes, upload
from test_cancel import cancel, first_delta_buffered
from test_streaming_routes import GatedFake, get_detail, send, sse_events, start_conversation

from bungalow.streamhub import SENDS_PER_CHAT, StreamHub, hub

ALICE = as_user("alice")


@pytest.fixture
def fake_openai() -> GatedFake:
    return GatedFake(models=["test-model"])


async def state(client: httpx.AsyncClient, cid: str, send_id: str, uid: str = "alice") -> str:
    response = await client.get(f"/api/conversations/{cid}/sends/{send_id}", headers=as_user(uid))
    assert response.status_code == 200, response.text
    return response.json()["state"]


async def test_a_send_is_running_then_landed_and_its_repeat_is_refused(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    cid = await start_conversation(client)
    assert await state(client, cid, "s1") == "unknown"
    gate = asyncio.Event()
    fake_openai.script_stream(["half", gate, " done"])
    task = asyncio.create_task(send(client, cid, "hello", stream=True, send_id="s1"))
    await first_delta_buffered(cid)
    assert await state(client, cid, "s1") == "running"
    repeat = await send(client, cid, "hello", stream=True, send_id="s1")
    assert repeat.status_code == 409
    assert repeat.json()["detail"] == {"error": "already_sent", "state": "running"}
    gate.set()
    assert (await task).status_code == 200
    assert await state(client, cid, "s1") == "landed"
    repeat = await send(client, cid, "hello", send_id="s1")
    assert repeat.json()["detail"] == {"error": "already_sent", "state": "landed"}
    assert len((await get_detail(client, cid))["messages"]) == 2
    # The same words again under an id of their own are another message.
    fake_openai.script_stream(["again"])
    assert (await send(client, cid, "hello", send_id="s2")).status_code == 201
    assert len((await get_detail(client, cid))["messages"]) == 4


async def test_a_refused_stopped_or_failed_send_is_back(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    cid = await start_conversation(client)
    refused = await send(client, cid, "x", reasoning_level="no such level", send_id="refused")
    assert refused.status_code == 422
    assert await state(client, cid, "refused") == "back"
    gate = asyncio.Event()
    fake_openai.script_stream(["half", gate])
    task = asyncio.create_task(send(client, cid, "hello", stream=True, send_id="stopped"))
    await first_delta_buffered(cid)
    assert (await cancel(client, cid)).status_code == 200
    await task
    assert await state(client, cid, "stopped") == "back"
    assert (await get_detail(client, cid))["draft"] == "hello"


async def test_only_its_owner_may_ask(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    cid = await start_conversation(client)
    path = f"/api/conversations/{cid}/sends/s1"
    assert (await client.get(path, headers=as_user("bob"))).status_code == 404
    assert (await client.get(path, headers=ALICE)).status_code == 200


def test_only_so_many_are_remembered() -> None:
    local = StreamHub()
    for n in range(SENDS_PER_CHAT + 5):
        local.end_preflight("c", local.begin_preflight("c", send_id=f"s{n}"))
    assert local.send_state("c", "s4") is None
    assert local.send_state("c", "s5") == "back"
    assert local.send_state("c", None) is None


async def test_a_new_chats_first_message_is_its_draft_until_it_is_sent(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    body = {"endpoint_id": "ep-1", "model": "test-model", "draft": "first words"}
    cid = (await client.post("/api/conversations", json=body, headers=ALICE)).json()["id"]
    assert (await get_detail(client, cid))["draft"] == "first words"
    fake_openai.script_stream(["ok"])
    sent = await send(client, cid, "first words", draft_seen="first words")
    assert sent.status_code == 201
    assert (await get_detail(client, cid))["draft"] is None
    body["draft"] = "x" * 64_001
    long = await client.post("/api/conversations", json=body, headers=ALICE)
    assert long.status_code == 201
    assert (await get_detail(client, long.json()["id"]))["draft"] is None


@pytest.mark.parametrize("streamed", [True, False])
async def test_a_stopped_turn_hands_its_uploads_back_whole(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake, streamed: bool
) -> None:
    await seed_model(app, vision=1)
    cid = await start_conversation(client)
    picture = (await upload(client, png_bytes((20, 20)), filename="p.png")).json()
    gate = asyncio.Event()
    fake_openai.script_stream(["half", gate])
    task = asyncio.create_task(
        send(client, cid, "look", stream=streamed, attachment_ids=[picture["id"]])
    )
    await first_delta_buffered(cid)
    assert (await cancel(client, cid)).status_code == 200
    response = await task
    end = sse_events(response.text)[-1] if streamed else response.json()
    (back,) = end["attachments"]
    assert (back["id"], back["filename"], back["kind"]) == (picture["id"], "p.png", "image")
    assert back["token_estimate"] == picture["token_estimate"]
    assert hub.get(cid) is None or hub.get(cid).done  # type: ignore[union-attr]
