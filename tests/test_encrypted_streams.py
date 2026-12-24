"""An encrypted project's running reply is streamed only to a browser that
has it unlocked: a reattach without the key is 423, and a stream already
attached ends at its next event once the unlock is gone (Lock). The reply
itself finishes and is stored."""

import asyncio

import httpx
import pytest
from conftest import as_user, seed_model
from fastapi import FastAPI
from test_encrypted_projects import (
    JSON,
    PASSWORD,
    allow,
    create,
    fast_kdf,  # noqa: F401 — autouse fixture
    https_client,
    key_cookie,
    new_chat,
)
from test_streaming_routes import GatedFake, sse_events, wait_for, wait_subscribers

from bungalow import keyring, toolloop
from bungalow.streamhub import hub


@pytest.fixture(autouse=True)
def every_delta(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(toolloop, "DELTA_FLUSH_S", 0)


@pytest.fixture
def fake_openai() -> GatedFake:
    return GatedFake(models=["test-model"])


async def running_reply(app: FastAPI, web: httpx.AsyncClient, fake: GatedFake):
    await allow(app, "alice")
    await seed_model(app)
    pid = (await create(web)).json()["id"]
    chat = await new_chat(web, pid)
    fake.gate_after = 3
    fake.script_stream(["One", "Two", "Three"])
    sender = asyncio.create_task(
        web.post(
            f"/api/conversations/{chat}/messages",
            json={"content": "q", "stream": True},
            headers=as_user("alice"),
        )
    )

    async def two_buffered() -> bool:
        generation = hub.get(chat)
        return generation is not None and len(generation.events) >= 2

    await wait_for(two_buffered)
    return pid, chat, sender


async def test_reattach_without_the_key_is_423(app: FastAPI, fake_openai: GatedFake) -> None:
    async with await https_client(app) as web, await https_client(app) as bare:
        pid, chat, sender = await running_reply(app, web, fake_openai)
        try:
            refused = await bare.get(f"/api/conversations/{chat}/stream", headers=as_user("alice"))
            assert refused.status_code == 423
            assert refused.json() == {"detail": "project_locked", "project_id": pid}
            assert "One" not in refused.text
            bare.cookies.set(keyring.COOKIE_PREFIX + pid, "bm9wZQ")
            stale = await bare.get(f"/api/conversations/{chat}/stream", headers=as_user("alice"))
            assert stale.status_code == 423
            watching = asyncio.create_task(
                web.get(f"/api/conversations/{chat}/stream", headers=as_user("alice"))
            )
            await wait_subscribers(chat, 2)
        finally:
            fake_openai.gate.set()
        control = await watching
        assert control.status_code == 200
        assert [e["type"] for e in sse_events(control.text)][-1] == "done"
        await sender


async def test_lock_ends_attached_streams_and_refuses_reattach(
    app: FastAPI, fake_openai: GatedFake
) -> None:
    async with await https_client(app) as web:
        pid, chat, sender = await running_reply(app, web, fake_openai)
        cookie = key_cookie(web, pid)
        watcher = asyncio.create_task(
            web.get(f"/api/conversations/{chat}/stream", headers=as_user("alice"))
        )
        await wait_subscribers(chat, 2)
        locked = await web.post(f"/api/projects/{pid}/lock", headers={**as_user("alice"), **JSON})
        assert locked.status_code == 204
        fake_openai.gate.set()
        for response in (await sender, await watcher):
            assert response.status_code in (200, 201)
            events = sse_events(response.text)
            assert [e["type"] for e in events] == ["content", "content"]
            assert "Three" not in response.text
        async with await https_client(app) as old:
            old.cookies.set(keyring.COOKIE_PREFIX + pid, cookie)
            again = await old.get(f"/api/conversations/{chat}/stream", headers=as_user("alice"))
        assert again.status_code == 423

        async def finished() -> bool:
            return hub.get(chat) is None

        await wait_for(finished)
        unlocked = await web.post(
            f"/api/projects/{pid}/unlock", json={"password": PASSWORD}, headers=as_user("alice")
        )
        assert unlocked.status_code == 200
        detail = (await web.get(f"/api/conversations/{chat}", headers=as_user("alice"))).json()
        assert detail["messages"][-1]["content"] == "OneTwoThree"
