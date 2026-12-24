"""A full disk: reads go on, a write is 507 ``disk_full``, a send's text
comes back marked as stored nowhere, and a start that can't finish serves
what can be read, its automatic replies held until it could. SQLite's own
limit on a database's pages stands in for the disk's."""

import asyncio
import errno
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import app_with, as_admin, as_user, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from mail_fixtures import new_chat, new_project, send_request
from test_drafts import start_conversation
from test_tool_loop import rows, sse

from bungalow import db as db_module
from bungalow import diskfull, identity, mail
from bungalow import main as main_module
from bungalow.db import connect, db_path

ALICE = as_user("alice")


def full(code: int = sqlite3.SQLITE_FULL) -> sqlite3.OperationalError:
    error = sqlite3.OperationalError("database or disk is full")
    error.sqlite_errorcode = code
    return error


@pytest.fixture
def no_room(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Every connection opened from the call on finds no page more."""

    def fill() -> None:
        real = db_module.connect

        async def capped(path: Path) -> Any:
            conn = await real(path)
            await conn.execute("PRAGMA max_page_count = 1")  # no lower than what it has
            return conn

        for name in ("bungalow.db", "bungalow.turnrun", "bungalow.main"):
            monkeypatch.setattr(f"{name}.connect", capped)

    return fill


def test_what_counts_as_a_full_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert diskfull.disk_full(full(), tmp_path)
    assert diskfull.disk_full(OSError(errno.ENOSPC, "x"), tmp_path)
    assert diskfull.disk_full(OSError(errno.EDQUOT, "x"), tmp_path)
    for other in (OSError(errno.EACCES, "x"), ValueError("x"), full(sqlite3.SQLITE_BUSY)):
        assert not diskfull.disk_full(other, tmp_path)
    # An I/O error is a full disk's only where there is no room.
    shm = full(sqlite3.SQLITE_IOERR | (19 << 8))
    assert not diskfull.disk_full(shm, tmp_path)

    class Usage:
        free = 4096

    monkeypatch.setattr(diskfull.shutil, "disk_usage", lambda _path: Usage)
    assert diskfull.disk_full(shm, tmp_path)
    assert diskfull.disk_full(full(sqlite3.SQLITE_CANTOPEN), tmp_path)


async def test_reads_go_on_and_a_write_says_why_it_could_not(
    app: FastAPI,
    client: httpx.AsyncClient,
    no_room: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await seed_model(app)
    cid = await start_conversation(client)
    no_room()
    long = "word " * 12_000
    saved = await client.put(f"/api/conversations/{cid}/draft", json={"draft": long}, headers=ALICE)
    assert saved.status_code == 507
    assert saved.json()["detail"] == {"error": "disk_full", "message": diskfull.MESSAGE}
    monkeypatch.setattr(diskfull, "nothing_left", lambda _dir: True)
    shown = await client.get("/api/admin/settings", headers=as_admin())
    assert shown.json()["disk_full"] is True
    said = [r for r in caplog.records if "requests meet a full disk" in r.getMessage()]
    again = await client.put(f"/api/conversations/{cid}/draft", json={"draft": long}, headers=ALICE)
    assert again.status_code == 507
    assert len(said) == 1  # and once a minute at most
    assert sum("requests meet a full disk" in r.getMessage() for r in caplog.records) == 1
    for path in ("/api/me", "/api/conversations", f"/api/conversations/{cid}"):
        assert (await client.get(path, headers=ALICE)).status_code == 200


async def test_a_person_noted_never_fails_a_request(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    written: list[str] = []
    real = identity._upsert_user

    async def counted(db: Any, who: identity.Identity) -> None:
        written.append(f"{who.uid} {who.username} {who.is_admin}")
        await real(db, who)

    monkeypatch.setattr(identity, "_upsert_user", counted)
    clock = [1000.0]
    monkeypatch.setattr(identity.time, "monotonic", lambda: clock[0])
    for _ in range(3):
        assert (await client.get("/api/me", headers=ALICE)).status_code == 200
    assert len(written) == 1
    await client.get("/api/me", headers=as_admin())  # another person, or name, or flag
    assert len(written) == 2
    clock[0] += identity.SEEN_EVERY_S + 1
    await client.get("/api/me", headers=ALICE)
    assert len(written) == 3

    async def fails(_db: Any, _who: Any) -> None:
        written.append("failed")
        raise full()

    monkeypatch.setattr(identity, "_upsert_user", fails)
    clock[0] += identity.SEEN_EVERY_S + 1
    for _ in range(2):  # tried again: it wasn't written
        assert (await client.get("/api/me", headers=ALICE)).status_code == 200
    assert written[3:] == ["failed", "failed"]


@pytest.mark.parametrize("stream", [True, False])
async def test_a_send_that_finds_no_room_gives_its_text_back_as_stored_nowhere(
    app: FastAPI, client: httpx.AsyncClient, no_room: Any, stream: bool
) -> None:
    await seed_model(app, context_length=131072)
    cid = await start_conversation(client)
    no_room()
    text = "word " * 12_000
    response = await client.post(
        f"/api/conversations/{cid}/messages",
        json={"content": text, "stream": stream},
        headers=ALICE,
    )
    if stream:
        end = sse(response)[-1]
        assert (end["type"], end["error"], end["draft_unsaved"]) == ("error", "disk_full", True)
        assert end["draft"].strip() == text.strip()
    else:
        assert response.status_code == 507, response.text
        assert response.json()["detail"]["error"] == "disk_full"
    assert await rows(app, cid) == []


async def test_a_start_that_cannot_finish_serves_reads_and_holds_automatic_replies(
    tmp_path: Path, fake_openai: FakeOpenAI, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with app_with(tmp_path, fake_openai) as (app, _client):
        conn = await connect(db_path(app.state.settings.data_dir))
        project = await new_project(conn)
        planner = await new_chat(conn, project, "Planner")
        await send_request(conn, planner, await new_chat(conn, project, "Critic"), "Q?")
        await conn.close()
    room = False
    real = mail.pause_waiting

    async def pausing(*args: Any, **kwargs: Any) -> Any:
        if not room:
            raise full()
        return await real(*args, **kwargs)

    monkeypatch.setattr(main_module.mail, "pause_waiting", pausing)
    monkeypatch.setattr(main_module, "SETTLE_AGAIN_S", 0.05)
    async with app_with(tmp_path, fake_openai, automatic=True) as (app, client):
        assert (await client.get(f"/api/conversations/{planner}", headers=ALICE)).status_code == 200
        shown = await client.get("/api/admin/settings", headers=as_admin())
        assert shown.json()["disk_full"] is True
        await asyncio.sleep(0.15)
        assert app.state.scheduler._task is None  # nothing may dispatch yet
        room = True
        for _ in range(200):
            if not app.state.start_unfinished:
                break
            await asyncio.sleep(0.01)
        assert app.state.scheduler._task is not None
        shown = await client.get("/api/admin/settings", headers=as_admin())
        assert shown.json()["disk_full"] is False
        conn = await connect(db_path(app.state.settings.data_dir))
        async with conn.execute("SELECT paused FROM mail_chains") as cursor:
            assert [row[0] for row in await cursor.fetchall()] == ["restart"]
        await conn.close()


async def test_the_database_stays_open_between_requests(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Its -wal and -shm files can't be made again on a full disk."""
    path = db_path(app.state.settings.data_dir)
    assert (await client.get("/api/me", headers=ALICE)).status_code == 200
    assert Path(f"{path}-wal").exists()
    assert Path(f"{path}-shm").exists()
