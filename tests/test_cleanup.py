"""The admin's inactivity cleanups: the Simple and Project sets at the cutoff
(exactly at it, just before, just after, a whole second), the pinned cutoff
re-read in UTC, the preview's figure over the set — a blob two doomed
projects share counted once, one a kept project shares not counted, hidden
and detached versions included — equal to the bytes that leave the disk;
work touched after the preview spared; a larger set refused as ``changed``;
busy chats, busy projects and an upload in flight counted by the preview,
kept by the run and reported; the Project cleanup with Project Mode off;
the people not selected untouched; each batch committed on its own, before
its files go; a request going away, the run cut short and a shutdown;
counts only in the logs; one cleanup at a time."""

import asyncio
import logging
import re
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import app_with, as_admin, as_user, seed_model, upload_attachment
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_attachments import insert_attachment, insert_byteless, insert_message, wait_until
from test_disk import new_chat, send_files, stored_bytes, upload_pdf
from test_files_upload import execute, new_project, put_file, query
from test_modes import switch
from test_streaming_routes import sse_events

from bungalow import deletion, filestore
from bungalow.db import connect, db_path
from bungalow.routes import admin_disk
from bungalow.routes.admin_disk import BUSY, CLEANUP_RUNNING
from bungalow.streamhub import StreamHub, hub

CUTOFF = "2026-06-01T12:00:00.000000+00:00"
STALE = "2026-05-01T00:00:00+00:00"
JSON = {"Content-Type": "application/json"}


async def stamp(app: FastAPI, table: str, item_id: str, when: str) -> None:
    await execute(app, f"UPDATE {table} SET updated_at = ? WHERE id = ?", when, item_id)


async def stamp_project(app: FastAPI, project_id: str, when: str = STALE) -> None:
    """The project and every chat in it."""
    await stamp(app, "projects", project_id, when)
    await execute(
        app, "UPDATE conversations SET updated_at = ? WHERE project_id = ?", when, project_id
    )


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


async def preview(
    client: httpx.AsyncClient, mode: str, uids: list[str], days: int = 1
) -> dict[str, Any]:
    response = await client.post(
        "/api/admin/disk/cleanup/preview",
        json={"mode": mode, "uids": uids, "days": days},
        headers=as_admin(),
    )
    assert response.status_code == 200, response.text
    return response.json()


async def cleanup(
    client: httpx.AsyncClient, mode: str, uids: list[str], *, count: int, cutoff: str = CUTOFF
) -> httpx.Response:
    return await client.post(
        "/api/admin/disk/cleanup",
        json={"mode": mode, "uids": uids, "cutoff": cutoff, "count": count},
        headers=as_admin(),
    )


async def ids_of(app: FastAPI, table: str) -> set[str]:
    return {row[0] for row in await query(app, f"SELECT id FROM {table}")}


async def put(
    client: httpx.AsyncClient, project_id: str, data: bytes, name: str, **kwargs: Any
) -> dict[str, Any]:
    response = await put_file(client, project_id, data, name, **kwargs)
    assert response.status_code == 201, response.text
    return response.json()["entry"]


async def chat_with_file(
    client: httpx.AsyncClient, project_id: str | None, data: bytes, uid: str = "alice"
) -> str:
    chat = await new_chat(client, project_id, uid=uid)
    await send_files(client, chat, await upload_attachment(client, data, uid=uid), uid=uid)
    return chat


async def idle_chats_with_files(app: FastAPI, n: int) -> list[Path]:
    """``n`` idle Simple chats of alice's, each holding a 7-byte attachment."""
    data_dir = app.state.settings.data_dir
    files = []
    for _ in range(n):
        message_id = await insert_message(data_dir)
        files.append((await insert_attachment(data_dir, age_s=0, message_id=message_id))[1])
    await execute(app, "UPDATE conversations SET updated_at = ?", STALE)
    return files


def park_after_commit(
    monkeypatch: pytest.MonkeyPatch, park: Callable[[int], Awaitable[None]]
) -> None:
    """``park(n)`` runs inside the cleanup's ``n``th batch, after its commit
    and before its unlink."""
    real = admin_disk.connect

    async def connect_parked(path: Path) -> Any:
        conn = await real(path)
        commit, batches = conn.commit, 0

        async def parked() -> None:
            nonlocal batches
            await commit()
            batches += 1
            await park(batches)

        conn.commit = parked  # type: ignore[method-assign]
        return conn

    monkeypatch.setattr(admin_disk, "connect", connect_parked)


def cleanup_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "admin cleanup" in r.getMessage()]


# --- the sets at the cutoff --------------------------------------------------------

EDGES = {
    "at": ("2026-06-01T12:00:00.000000+00:00", True),
    "at, a whole second": ("2026-06-01T12:00:00+00:00", True),
    "just before": ("2026-06-01T11:59:59.999999+00:00", True),
    "just after": ("2026-06-01T12:00:00.000001+00:00", False),
    "a second after, whole": ("2026-06-01T12:00:01+00:00", False),
}


async def test_the_simple_set_at_the_cutoff(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    chats = {}
    for name, (when, _) in EDGES.items():
        chats[name] = await new_chat(client)
        await stamp(app, "conversations", chats[name], when)
    in_project = await new_chat(client, await new_project(client))
    await stamp(app, "conversations", in_project, STALE)  # idle, but never a Simple chat
    doomed = {chats[name] for name, (_, selected) in EDGES.items() if selected}
    # The same instant written in any offset is the same cutoff, re-read in UTC.
    for cutoff in (CUTOFF, "2026-06-01T14:00:00+02:00", "2026-06-01T12:00:00Z"):
        response = await cleanup(client, "simple", ["alice"], count=len(doomed) - 1, cutoff=cutoff)
        assert response.status_code == 409, response.text
        figures = response.json()["detail"]["figures"]
        assert (figures["cutoff"], figures["count"]) == (CUTOFF, len(doomed))
    response = await cleanup(client, "simple", ["alice"], count=len(doomed))
    assert response.json() == {"deleted": 3, "kept_in_use": 0, "bytes_freed": 0, "preview_bytes": 0}
    assert await ids_of(app, "conversations") == set(chats.values()) - doomed | {in_project}


async def test_the_project_set_at_the_cutoff_counts_its_chats(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """A project's last interaction is its own or its newest chat's."""
    await seed_model(app)
    projects = {}
    for name, (when, _) in EDGES.items():
        on_its_own = await new_project(client, name=f"{name} alone")
        await stamp(app, "projects", on_its_own, when)
        through_a_chat = await new_project(client, name=f"{name} by chat")
        chat = await new_chat(client, through_a_chat)
        await stamp(app, "projects", through_a_chat, STALE)
        await stamp(app, "conversations", chat, when)
        projects[name] = (on_its_own, through_a_chat)
    doomed = {pid for name, (_, selected) in EDGES.items() if selected for pid in projects[name]}
    simple = await new_chat(client)
    await stamp(app, "conversations", simple, STALE)  # idle, but not in a project
    response = await cleanup(client, "project", ["alice"], count=len(doomed) - 1)
    assert response.json()["detail"]["figures"]["count"] == len(doomed)
    response = await cleanup(client, "project", ["alice"], count=len(doomed))
    assert response.json()["deleted"] == 6
    kept = {pid for pair in projects.values() for pid in pair} - doomed
    assert await ids_of(app, "projects") == kept
    assert simple in await ids_of(app, "conversations")


async def test_the_preview_counts_from_now_and_names_the_people_matched(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    for uid, data in (("alice", b"alice has more bytes"), ("bob", b"bob")):
        await stamp(app, "conversations", await chat_with_file(client, None, data, uid=uid), STALE)
    await new_chat(client, uid="carol")  # selected, but nothing idle
    before = datetime.now(UTC)
    body = await preview(client, "simple", ["carol", "bob", "ghost", "alice"], days=90)
    after = datetime.now(UTC)
    assert set(body) == {"cutoff", "count", "bytes", "uids_matched"}
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}\+00:00", body["cutoff"])
    cutoff = datetime.fromisoformat(body["cutoff"])
    assert before - timedelta(days=90) <= cutoff <= after - timedelta(days=90)
    # Largest first, as the people table lists them; unknown and unmatched uids left out.
    assert body["uids_matched"] == ["alice", "bob"]
    assert (body["count"], body["bytes"]) == (2, len(b"alice has more bytes") + len(b"bob"))
    nobody = await preview(client, "simple", ["ghost"])
    assert (nobody["count"], nobody["bytes"], nobody["uids_matched"]) == (0, 0, [])


async def test_the_cutoff_must_be_a_day_old(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    recent = (datetime.now(UTC) - timedelta(hours=23)).isoformat()
    response = await cleanup(client, "simple", ["alice"], count=0, cutoff=recent)
    assert response.status_code == 422, response.text
    old_enough = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    response = await cleanup(client, "simple", ["alice"], count=0, cutoff=old_enough)
    assert response.status_code == 200, response.text


# --- the figure is what leaves the disk -------------------------------------------


async def test_the_simple_figure_is_what_leaves_the_disk(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app, vision=True)
    first = await new_chat(client)
    await send_files(
        client, first, await upload_attachment(client, b"a note"), await upload_pdf(client, 2)
    )
    second = await chat_with_file(client, None, b"another note")
    fresh = await chat_with_file(client, None, b"touched today")
    unsent = await upload_attachment(client, b"not sent: the janitor's")
    bobs = await chat_with_file(client, None, b"bob's idle note", uid="bob")
    for chat in (first, second, bobs):
        await stamp(app, "conversations", chat, STALE)
    figures = await preview(client, "simple", ["alice"])
    freed = await query(
        app,
        "SELECT COALESCE(SUM(a.size), 0) FROM attachments a JOIN messages m ON m.id = a.message_id"
        " WHERE m.conversation_id IN (?, ?)",
        first,
        second,
    )
    assert (figures["count"], figures["bytes"]) == (2, freed[0][0])
    before = stored_bytes(app)
    response = await cleanup(
        client, "simple", ["alice"], count=figures["count"], cutoff=figures["cutoff"]
    )
    assert response.json() == {
        "deleted": 2,
        "kept_in_use": 0,
        "bytes_freed": figures["bytes"],
        "preview_bytes": 0,
    }
    assert before - stored_bytes(app) == figures["bytes"]
    assert await ids_of(app, "conversations") == {fresh, bobs}
    assert unsent["id"] in await ids_of(app, "attachments")


async def test_the_project_figure_counts_each_blob_once_over_the_set(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    data_dir = app.state.settings.data_dir
    doomed_a = await new_project(client, name="A")
    doomed_b = await new_project(client, name="B")
    kept = await new_project(client, name="Kept")
    await put(client, doomed_a, b"shared by A and B", "ab.txt")
    await put(client, doomed_b, b"shared by A and B", "ab.txt")
    await put(client, doomed_a, b"shared with the kept one", "k.txt")
    await put(client, kept, b"shared with the kept one", "k.txt")
    first = await put(client, doomed_a, b"version one", "v.txt")
    await put(client, doomed_a, b"version two!", "v.txt", on_conflict="replace")
    # A hidden version and a detached one, each kept by a row that owns no
    # bytes — the detached one's sent in one of B's chats, since a row not
    # sent yet goes with its file.
    hidden = first["latest"]["id"]
    await execute(app, "UPDATE project_file_versions SET hidden_at = 't' WHERE id = ?", hidden)
    await insert_byteless(data_dir, hidden)
    gone = await put(client, doomed_b, b"detached bytes", "d.txt")
    keeper = await new_chat(client, doomed_b)
    await execute(
        app,
        "INSERT INTO messages (id, conversation_id, role, content, created_at)"
        " VALUES ('kept-by', ?, 'user', 'hi', 't')",
        keeper,
    )
    await insert_byteless(data_dir, gone["latest"]["id"], message_id="kept-by")
    response = await client.delete(
        f"/api/projects/{doomed_b}/entries/{gone['id']}", headers=as_user("alice") | JSON
    )
    assert response.status_code == 204
    detached = await query(
        app, "SELECT entry_id FROM project_file_versions WHERE id = ?", gone["latest"]["id"]
    )
    assert detached == [(None,)]
    await chat_with_file(client, doomed_a, b"in chat A")
    await chat_with_file(client, doomed_b, b"in chat B")
    await new_chat(client, kept)
    bobs = await new_project(client, uid="bob")
    await put(client, bobs, b"shared by A and B", "ab.txt", uid="bob")
    for project in (doomed_a, doomed_b, bobs):
        await stamp_project(app, project)
    # A preview directory per blob, so the report can measure the doomed ones.
    blobs = dict(await query(app, "SELECT id, size FROM file_blobs WHERE owner_uid = 'alice'"))
    shared_with_kept = next(
        blob for blob, size in blobs.items() if size == len(b"shared with the kept one")
    )
    previews = {}
    for n, blob_id in enumerate(blobs):
        directory = filestore.preview_dir(data_dir, blob_id)
        directory.mkdir(parents=True)
        (directory / "image-2048.png").write_bytes(b"p" * (100 + n))
        previews[blob_id] = 100 + n

    expected = sum(
        map(
            len,
            (
                b"shared by A and B",  # once, though both doomed projects hold it
                b"version one",  # hidden
                b"version two!",
                b"detached bytes",
                b"in chat A",
                b"in chat B",
            ),
        )
    )
    figures = await preview(client, "project", ["alice"])
    assert (figures["count"], figures["bytes"]) == (2, expected)
    before = stored_bytes(app)
    response = await cleanup(client, "project", ["alice"], count=2, cutoff=figures["cutoff"])
    assert response.json() == {
        "deleted": 2,
        "kept_in_use": 0,
        "bytes_freed": expected,
        "preview_bytes": sum(size for b, size in previews.items() if b != shared_with_kept),
    }
    assert before - stored_bytes(app) == expected
    assert await ids_of(app, "projects") == {kept, bobs}
    assert await ids_of(app, "file_blobs") - {shared_with_kept} == {
        row[0] for row in await query(app, "SELECT id FROM file_blobs WHERE owner_uid = 'bob'")
    }
    assert filestore.blob_path(data_dir, shared_with_kept).exists()
    assert filestore.preview_dir(data_dir, shared_with_kept).exists()
    assert await query(app, "SELECT COUNT(*) FROM attachments WHERE version_id IS NOT NULL") == [
        (0,)
    ]


# --- what the run spares ----------------------------------------------------------


@pytest.fixture
def landing(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Hooks run while the cleanup winds its chats down — after it has
    selected, before its first transaction: chat id → coroutine factory."""
    hooks: dict[str, Any] = {}
    real = hub.wind_down

    async def wind_down(chat_id: str, **kwargs: Any) -> bool:
        if chat_id in hooks:
            await hooks[chat_id]()
        return await real(chat_id, **kwargs)

    monkeypatch.setattr(hub, "wind_down", wind_down)
    return hooks


async def test_a_chat_touched_after_the_preview_is_spared(
    app: FastAPI, client: httpx.AsyncClient, landing: dict[str, Any]
) -> None:
    await seed_model(app)
    before_the_run, during_the_run, idle = [await new_chat(client) for _ in range(3)]
    for chat in (before_the_run, during_the_run, idle):
        await stamp(app, "conversations", chat, STALE)
    figures = await preview(client, "simple", ["alice"])
    assert figures["count"] == 3
    rename = await client.put(
        f"/api/conversations/{before_the_run}", json={"title": "Renamed"}, headers=as_user("alice")
    )
    assert rename.status_code == 200
    landing[during_the_run] = lambda: stamp(app, "conversations", during_the_run, now_iso())
    response = await cleanup(client, "simple", ["alice"], count=3, cutoff=figures["cutoff"])
    assert response.json()["deleted"] == 1
    assert response.json()["kept_in_use"] == 0
    assert await ids_of(app, "conversations") == {before_the_run, during_the_run}


async def test_a_project_touched_after_the_preview_is_spared(
    app: FastAPI, client: httpx.AsyncClient, landing: dict[str, Any]
) -> None:
    await seed_model(app)
    renamed, touched, idle = [await new_project(client, name=n) for n in ("R", "T", "I")]
    touched_chat = await new_chat(client, touched)
    await new_chat(client, idle)
    for project in (renamed, touched, idle):
        await stamp_project(app, project)
    figures = await preview(client, "project", ["alice"])
    assert figures["count"] == 3
    response = await client.put(
        f"/api/projects/{renamed}", json={"name": "Renamed"}, headers=as_user("alice")
    )
    assert response.status_code == 200
    landing[touched_chat] = lambda: stamp(app, "projects", touched, now_iso())
    response = await cleanup(client, "project", ["alice"], count=3, cutoff=figures["cutoff"])
    assert (response.json()["deleted"], response.json()["kept_in_use"]) == (1, 0)
    assert await ids_of(app, "projects") == {renamed, touched}


async def test_a_larger_set_at_the_pinned_cutoff_deletes_nothing(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    first = await chat_with_file(client, None, b"first")
    await stamp(app, "conversations", first, STALE)
    figures = await preview(client, "simple", ["alice"])
    assert figures["count"] == 1
    second = await chat_with_file(client, None, b"second!")
    await stamp(app, "conversations", second, STALE)
    before = stored_bytes(app)
    response = await cleanup(client, "simple", ["alice"], count=1, cutoff=figures["cutoff"])
    assert response.status_code == 409
    assert response.json() == {
        "detail": {
            "error": "changed",
            "message": "More matches than the figures you confirmed.",
            "figures": {
                "cutoff": figures["cutoff"],
                "count": 2,
                "bytes": len(b"first") + len(b"second!"),
                "uids_matched": ["alice"],
            },
        }
    }
    assert await ids_of(app, "conversations") == {first, second}
    assert stored_bytes(app) == before


async def test_busy_chats_are_kept_and_reported(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, landing: dict[str, Any]
) -> None:
    """A generation running when the cleanup selects (never wound down: its
    reply lands), a pre-flight, and one that begins after the selection
    (the check inside the transaction). The preview counts the busy ones,
    so its figures are what the run is confirmed with."""
    await seed_model(app)
    generating, preflight, late, idle = [await new_chat(client) for _ in range(4)]
    for chat in (generating, preflight, late, idle):
        await stamp(app, "conversations", chat, STALE)
    release = asyncio.Event()
    fake_openai.script_stream(["Hel", release, "lo"])
    sending = asyncio.create_task(
        client.post(
            f"/api/conversations/{generating}/messages",
            json={"content": "hi", "stream": True},
            headers=as_user("alice"),
        )
    )
    await wait_until(lambda: (g := hub.get(generating)) is not None and len(g.events) >= 1)
    stops = [(preflight, hub.begin_preflight(preflight))]

    async def begins() -> None:
        stops.append((late, hub.begin_preflight(late)))

    landing[late] = begins
    try:
        figures = await preview(client, "simple", ["alice"])
        assert figures["count"] == 4
        response = await cleanup(
            client, "simple", ["alice"], count=figures["count"], cutoff=figures["cutoff"]
        )
        assert response.json() == {
            "deleted": 1,
            "kept_in_use": 3,
            "bytes_freed": 0,
            "preview_bytes": 0,
        }
    finally:
        for chat, stop in stops:
            hub.end_preflight(chat, stop)
        release.set()
    assert sse_events((await asyncio.wait_for(sending, 5)).text)[-1]["type"] == "done"
    assert await ids_of(app, "conversations") == {generating, preflight, late}


async def test_busy_projects_and_an_upload_in_flight_are_kept_and_reported(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, landing: dict[str, Any]
) -> None:
    await seed_model(app)
    generating, uploading, late, idle = [
        await new_project(client, name=n) for n in ("G", "U", "L", "I")
    ]
    generating_chat = await new_chat(client, generating)
    late_chat = await new_chat(client, late)
    await new_chat(client, idle)
    for project in (generating, uploading, late, idle):
        await stamp_project(app, project)
    release = asyncio.Event()
    fake_openai.script_stream(["Hel", release, "lo"])
    sending = asyncio.create_task(
        client.post(
            f"/api/conversations/{generating_chat}/messages",
            json={"content": "hi", "stream": True},
            headers=as_user("alice"),
        )
    )
    resume = asyncio.Event()

    async def body() -> AsyncIterator[bytes]:
        yield b"first half, "
        await resume.wait()
        yield b"second half"

    uploading_file = asyncio.create_task(
        put_file(client, uploading, body(), "late.txt", length=len(b"first half, second half"))
    )
    await wait_until(lambda: (g := hub.get(generating_chat)) is not None and len(g.events) >= 1)
    await wait_until(lambda: "alice" in app.state.store_uploads)
    assert app.state.store_uploads["alice"].project_id == uploading
    stops = []

    async def begins() -> None:
        stops.append(hub.begin_preflight(late_chat))

    landing[late_chat] = begins
    try:
        figures = await preview(client, "project", ["alice"])
        assert figures["count"] == 4
        response = await cleanup(
            client, "project", ["alice"], count=figures["count"], cutoff=figures["cutoff"]
        )
        assert response.json() == {
            "deleted": 1,
            "kept_in_use": 3,
            "bytes_freed": 0,
            "preview_bytes": 0,
        }
    finally:
        for stop in stops:
            hub.end_preflight(late_chat, stop)
        release.set()
        resume.set()
    assert sse_events((await asyncio.wait_for(sending, 5)).text)[-1]["type"] == "done"
    assert (await asyncio.wait_for(uploading_file, 5)).status_code == 201
    assert await ids_of(app, "projects") == {generating, uploading, late}


async def test_a_project_cleanup_runs_while_project_mode_is_off(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Turning the mode off first stops new use; its data stays until deleted here."""
    await seed_model(app)
    data_dir = app.state.settings.data_dir
    project = await new_project(client)
    await put(client, project, b"kept until deleted here", "k.txt")
    ((blob,),) = await query(app, "SELECT id FROM file_blobs")
    await stamp_project(app, project)
    await switch(client, False)
    figures = await preview(client, "project", ["alice"])
    assert figures["count"] == 1
    response = await cleanup(
        client, "project", ["alice"], count=figures["count"], cutoff=figures["cutoff"]
    )
    assert response.status_code == 200, response.text
    assert response.json()["deleted"] == 1
    assert await ids_of(app, "projects") == set()
    assert not filestore.blob_path(data_dir, blob).exists()


def test_busy_is_a_live_generation_or_a_preflight() -> None:
    async def scenario() -> None:
        local = StreamHub()
        assert not local.busy("c")
        stop = local.begin_preflight("c")
        assert local.busy("c")
        local.end_preflight("c", stop)
        assert not local.busy("c")
        release = asyncio.Event()

        async def work(generation: Any) -> None:
            await release.wait()

        generation = local.start("c", work)
        assert local.busy("c")
        release.set()
        while not generation.done:
            await asyncio.sleep(0)
        assert not local.busy("c")

    asyncio.run(scenario())


async def test_the_shared_delete_helpers_report_what_they_took(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """The owners' delete routes and the cleanup share them: ownership is
    checked, the counts and the rows' bytes come back, and the unlink after
    the commit frees exactly those bytes, once."""
    await seed_model(app)
    data_dir = app.state.settings.data_dir
    chat = await chat_with_file(client, None, b"chat bytes")
    project = await new_project(client)
    await put(client, project, b"project bytes", "p.txt")
    await chat_with_file(client, project, b"in the project")
    conn = await connect(db_path(data_dir))
    try:
        assert await deletion.delete_chat_rows(conn, "bob", [chat]) == deletion.Deleted()
        assert await deletion.delete_project_rows(conn, "bob", project) == deletion.Deleted()
        chat_rows = await deletion.delete_chat_rows(conn, "alice", [chat])
        project_rows = await deletion.delete_project_rows(conn, "alice", project)
        await conn.commit()
    finally:
        await conn.close()
    assert (chat_rows.chats, chat_rows.attachments, chat_rows.bytes) == (1, 1, len(b"chat bytes"))
    assert (
        project_rows.projects,
        project_rows.chats,
        project_rows.attachments,
        project_rows.entries,
        len(project_rows.blobs),
        project_rows.bytes,
    ) == (1, 1, 1, 1, 1, len(b"project bytes") + len(b"in the project"))
    before = stored_bytes(app)
    freed = [deletion.unlink_deleted(data_dir, rows) for rows in (chat_rows, project_rows)]
    assert [bytes_freed for bytes_freed, _ in freed] == [chat_rows.bytes, project_rows.bytes]
    assert before - stored_bytes(app) == chat_rows.bytes + project_rows.bytes
    assert deletion.unlink_deleted(data_dir, project_rows) == (0, 0)
    assert await ids_of(app, "conversations") == set()


# --- scope, batches, logs, one at a time ------------------------------------------


async def test_the_people_not_selected_are_untouched(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    mine = await chat_with_file(client, None, b"mine")
    theirs = await chat_with_file(client, None, b"theirs", uid="bob")
    my_project = await new_project(client)
    their_project = await new_project(client, uid="bob")
    await put(client, their_project, b"bob's file", "b.txt", uid="bob")
    for chat in (mine, theirs):
        await stamp(app, "conversations", chat, STALE)
    for project in (my_project, their_project):
        await stamp_project(app, project)
    bobs_bytes = stored_bytes(app) - len(b"mine")
    for mode in ("simple", "project"):
        response = await cleanup(client, mode, ["alice", "ghost"], count=1)
        assert response.json()["deleted"] == 1
    assert await ids_of(app, "conversations") == {theirs}
    assert await ids_of(app, "projects") == {their_project}
    assert stored_bytes(app) == bobs_bytes


async def test_each_simple_batch_commits_on_its_own(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fifty chats per transaction: a failure in the second leaves the first
    committed and its files gone, the second whole, the locks free, and the
    log naming the counts so far."""
    await seed_model(app)
    data_dir = app.state.settings.data_dir
    files = []
    for _ in range(51):
        message_id = await insert_message(data_dir)
        files.append((await insert_attachment(data_dir, age_s=0, message_id=message_id))[1])
    await execute(app, "UPDATE conversations SET updated_at = ?", STALE)
    calls = 0
    real = deletion.delete_chat_rows

    async def second_fails(*args: Any) -> deletion.Deleted:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("the second batch fails")
        return await real(*args)

    monkeypatch.setattr(deletion, "delete_chat_rows", second_fails)
    with caplog.at_level(logging.INFO, logger="bungalow"), pytest.raises(RuntimeError):
        await cleanup(client, "simple", ["alice"], count=51)
    assert await query(app, "SELECT COUNT(*) FROM conversations") == [(1,)]
    rows = await query(app, "SELECT stored_path FROM attachments")
    assert len(rows) == 1 and (data_dir / rows[0][0]).exists()
    assert sum(path.exists() for path in files) == 1
    failed = [r.getMessage() for r in caplog.records if "admin cleanup failed" in r.getMessage()]
    assert len(failed) == 1
    assert re.fullmatch(
        r"admin cleanup failed mode=simple by=admin users=1 cutoff=\S+ deleted=50 kept=0"
        r" attachments=50 blobs=0 bytes=350 error=RuntimeError",
        failed[0],
    )
    await wait_until(lambda: not app.state.cleanup_lock.locked())
    assert not app.state.janitor_lock.locked()
    monkeypatch.setattr(deletion, "delete_chat_rows", real)
    assert (await cleanup(client, "simple", ["alice"], count=1)).json()["deleted"] == 1


async def test_each_project_is_its_own_transaction(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app)
    data_dir = app.state.settings.data_dir
    first, second = await new_project(client, name="First"), await new_project(client, name="Next")
    for project, data in ((first, b"first file"), (second, b"second file")):
        await put(client, project, data, "f.txt")
        await stamp_project(app, project)
    calls = 0
    real = deletion.delete_project_rows

    async def second_fails(*args: Any) -> deletion.Deleted:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("the second project fails")
        return await real(*args)

    monkeypatch.setattr(deletion, "delete_project_rows", second_fails)
    with pytest.raises(RuntimeError):
        await cleanup(client, "project", ["alice"], count=2)
    (survivor,) = await ids_of(app, "projects")
    blobs = await query(app, "SELECT id FROM file_blobs")
    assert len(blobs) == 1 and filestore.blob_path(data_dir, blobs[0][0]).exists()
    assert stored_bytes(app) == len(b"first file" if survivor == first else b"second file")


async def test_each_batch_is_committed_before_its_files_go(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row whose file is gone is a broken attachment; a file with no row is harmless."""
    await seed_model(app)
    data_dir = app.state.settings.data_dir
    await idle_chats_with_files(app, 2)
    doomed = await ids_of(app, "conversations")
    seen: list[int] = []
    real = deletion.unlink_deleted

    def unlink_deleted(root: Path, result: deletion.Deleted) -> tuple[int, int]:
        with sqlite3.connect(db_path(data_dir)) as other:
            (left,) = other.execute(
                f"SELECT COUNT(*) FROM conversations WHERE id IN ({','.join('?' * len(doomed))})",
                list(doomed),
            ).fetchone()
        seen.append(left)
        return real(root, result)

    monkeypatch.setattr(deletion, "unlink_deleted", unlink_deleted)
    response = await cleanup(client, "simple", ["alice"], count=2)
    assert response.json()["deleted"] == 2
    assert seen == [0]


async def test_a_request_that_goes_away_leaves_its_batch_to_finish(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await seed_model(app)
    (path,) = await idle_chats_with_files(app, 1)
    entered, release = asyncio.Event(), asyncio.Event()

    async def park(batch: int) -> None:
        entered.set()
        await release.wait()

    park_after_commit(monkeypatch, park)
    with caplog.at_level(logging.INFO, logger="bungalow"):
        request = asyncio.create_task(cleanup(client, "simple", ["alice"], count=1))
        await asyncio.wait_for(entered.wait(), 5)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert await ids_of(app, "conversations") == set() and path.exists()
        release.set()
        await wait_until(lambda: not app.state.cleanup_lock.locked())
    assert not app.state.janitor_lock.locked() and not app.state.disk_tasks
    assert not path.exists()
    assert cleanup_lines(caplog) == [
        (
            f"admin cleanup mode=simple by=admin users=1 cutoff={CUTOFF} deleted=1 kept=0"
            " attachments=1 blobs=0 bytes=7"
        )
    ]


async def test_a_run_cut_short_logs_its_counts_so_far(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The request gone, then the run itself cancelled (the loop's teardown)
    between the second batch's commit and its unlink: that batch's files
    are left for the shell cleanup, and the log names the counts the first
    batch reached."""
    await seed_model(app)
    files = await idle_chats_with_files(app, 51)
    entered = asyncio.Event()

    async def park(batch: int) -> None:
        if batch == 2:
            entered.set()
            await asyncio.Event().wait()

    park_after_commit(monkeypatch, park)
    with caplog.at_level(logging.INFO, logger="bungalow"):
        request = asyncio.create_task(cleanup(client, "simple", ["alice"], count=51))
        await asyncio.wait_for(entered.wait(), 5)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        (task,) = app.state.disk_tasks
        task.cancel()
        await wait_until(lambda: not app.state.cleanup_lock.locked())
    assert not app.state.janitor_lock.locked() and not app.state.disk_tasks
    assert await query(app, "SELECT COUNT(*) FROM conversations") == [(0,)]
    assert sum(path.exists() for path in files) == 1
    assert cleanup_lines(caplog) == [
        (
            f"admin cleanup failed mode=simple by=admin users=1 cutoff={CUTOFF} deleted=50"
            " kept=0 attachments=50 blobs=0 bytes=350 error=CancelledError"
        )
    ]


async def test_shutdown_stops_a_cleanup_at_a_batch_boundary_and_waits_for_it(
    tmp_path: Path,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    entered = asyncio.Event()
    stop: asyncio.Event | None = None

    async def park(batch: int) -> None:
        assert stop is not None
        entered.set()
        await stop.wait()

    park_after_commit(monkeypatch, park)
    with caplog.at_level(logging.INFO, logger="bungalow"):
        async with app_with(tmp_path, fake_openai) as (app, client):
            stop = app.state.disk_stop
            await seed_model(app)
            files = await idle_chats_with_files(app, 51)
            request = asyncio.create_task(cleanup(client, "simple", ["alice"], count=51))
            await asyncio.wait_for(entered.wait(), 5)
        # The lifespan has ended: it set disk_stop and waited for the run.
        assert not app.state.cleanup_lock.locked() and not app.state.janitor_lock.locked()
        assert not app.state.disk_tasks
        assert sum(path.exists() for path in files) == 1
        response = await asyncio.wait_for(request, 5)
    assert response.json() == {
        "deleted": 50,
        "kept_in_use": 0,
        "bytes_freed": 350,
        "preview_bytes": 0,
    }
    assert await query(app, "SELECT COUNT(*) FROM conversations") == [(1,)]
    assert cleanup_lines(caplog) == [
        "admin cleanup stopped for shutdown mode=simple by=admin left=1",
        (
            f"admin cleanup mode=simple by=admin users=1 cutoff={CUTOFF} deleted=50 kept=0"
            " attachments=50 blobs=0 bytes=350"
        ),
    ]


async def test_a_project_cleanup_stops_at_a_project_boundary(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app)
    for name in ("First", "Next"):
        project = await new_project(client, name=name)
        await put(client, project, name.encode(), "f.txt")
        await stamp_project(app, project)

    async def park(batch: int) -> None:
        app.state.disk_stop.set()

    park_after_commit(monkeypatch, park)
    response = await cleanup(client, "project", ["alice"], count=2)
    assert (response.json()["deleted"], response.json()["kept_in_use"]) == (1, 0)
    assert len(await ids_of(app, "projects")) == 1
    assert len(await query(app, "SELECT id FROM file_blobs")) == 1


async def test_the_logs_carry_counts_only(
    app: FastAPI, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    await seed_model(app)
    chat = await new_chat(client, title="Parsnip plans")
    await send_files(
        client, chat, await upload_attachment(client, b"secret", filename="turnip-ledger.txt")
    )
    project = await new_project(client, name="Beetroot vault")
    await put(client, project, b"radish", "radish-notes.txt")
    await stamp(app, "conversations", chat, STALE)
    await stamp_project(app, project)
    with caplog.at_level(logging.DEBUG, logger="bungalow"):
        simple = await cleanup(client, "simple", ["alice"], count=1)
        projects = await cleanup(client, "project", ["alice"], count=1)
    assert simple.json()["deleted"] == projects.json()["deleted"] == 1
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("bungalow")]
    assert [line for line in ours if "admin cleanup" in line] == [
        (
            f"admin cleanup mode=simple by=admin users=1 cutoff={CUTOFF} deleted=1 kept=0"
            f" attachments=1 blobs=0 bytes={len(b'secret')}"
        ),
        (
            f"admin cleanup mode=project by=admin users=1 cutoff={CUTOFF} deleted=1 kept=0"
            f" attachments=0 blobs=1 bytes={len(b'radish')}"
        ),
    ]
    for text in ours:
        for secret in ("Parsnip", "turnip", "Beetroot", "radish", chat, project):
            assert secret not in text, text


async def test_one_cleanup_at_a_time_and_no_other_action_beside_it(
    app: FastAPI, client: httpx.AsyncClient, landing: dict[str, Any]
) -> None:
    await seed_model(app)
    chat = await new_chat(client)
    await stamp(app, "conversations", chat, STALE)
    entered, release = asyncio.Event(), asyncio.Event()

    async def parked() -> None:
        entered.set()
        await release.wait()

    landing[chat] = parked
    first = asyncio.create_task(cleanup(client, "simple", ["alice"], count=1))
    await asyncio.wait_for(entered.wait(), 5)
    try:
        again = await cleanup(client, "project", ["alice"], count=0)
        assert (again.status_code, again.json()) == (409, {"detail": CLEANUP_RUNNING})
        for path, body in (
            ("/api/admin/disk/janitor", {}),
            ("/api/admin/disk/cache/clear", {}),
            ("/api/admin/disk/strays/delete", {"files": 0, "bytes": 0}),
        ):
            response = await client.post(path, json=body, headers=as_admin())
            assert (response.status_code, response.json()) == (409, {"detail": BUSY}), path
        # The figures and a preview still answer.
        assert (await client.get("/api/admin/disk", headers=as_admin())).status_code == 200
        assert (await preview(client, "simple", ["alice"]))["count"] == 1
    finally:
        release.set()
    assert (await asyncio.wait_for(first, 5)).json()["deleted"] == 1
    assert (await client.post("/api/admin/disk/janitor", json={}, headers=as_admin())).is_success


async def test_the_project_cleanup_closes_to_the_scheduler_first_and_tells_the_feed(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from feed_fixtures import open_feed

    await seed_model(app)
    project = await new_project(client, name="Idle")
    await new_chat(client, project)
    await stamp_project(app, project)
    await execute(app, "UPDATE projects SET auto_paused = 'stopped' WHERE id = ?", project)
    closed: list[bool] = []
    real = hub.wind_down

    async def watched(chat_id: str, **kwargs: Any) -> bool:
        closing = app.state.scheduler.closing
        closed.append(chat_id in closing and project in closing)
        return await real(chat_id, **kwargs)

    monkeypatch.setattr(hub, "wind_down", watched)
    async with open_feed(app) as stream:
        state = await stream.until("snapshot")
        assert state["projects"][project]["auto_paused"] == "stopped"
        response = await cleanup(client, "project", ["alice"], count=1)
        assert response.json()["deleted"] == 1
        cleared = await stream.until("project", project=project)
        assert (cleared["auto_paused"], cleared["paused"], cleared["needs_you"]) == (None, [], 0)
    # Closed before its chats wind down; forgotten once the run is over.
    assert closed == [True]
    assert app.state.scheduler.closing == set()
