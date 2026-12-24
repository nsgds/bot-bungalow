"""M9.2a: the streamed project-file upload (``POST /api/projects/{id}/files``)
and ``GET /api/storage``. The stored bytes and rows, the refusals made before
a byte is read, the length and stall rules, disconnects and cancellation
(mid-stream and during the finalize), the dedup heal, the quota and the disk
floor, the conflict policies and their re-evaluation at finalize (a folder
moved or merged away meanwhile included), the upload slots, the row caps,
streaming without buffering, and the WAL left free while an upload stalls —
plus the Simple attachment's low-disk refusal."""

import asyncio
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import time
import tracemalloc
import urllib.parse
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

import aiosqlite
import httpx
import pytest
from conftest import UPLOAD_HEADERS, as_admin, as_user, seed_model, upload_attachment
from fastapi import FastAPI
from pdf_fixtures import simple_pdf

from bungalow import filestore
from bungalow.db import connect, db_path
from bungalow.routes import files as files_routes

MIB = 1024 * 1024
GIB = 1024 * MIB
STREAM = {"Content-Type": "application/octet-stream", **UPLOAD_HEADERS}


class DiskUsage(NamedTuple):
    total: int
    used: int
    free: int


def disk(monkeypatch: pytest.MonkeyPatch, free: int | list[int]) -> None:
    """Fake the data disk's free space; a one-item list can be changed later."""
    box = free if isinstance(free, list) else [free]
    monkeypatch.setattr(shutil, "disk_usage", lambda path: DiskUsage(0, 0, box[0]))


async def new_project(client: httpx.AsyncClient, uid: str = "alice", name: str = "Garden") -> str:
    response = await client.post("/api/projects", json={"name": name}, headers=as_user(uid))
    assert response.status_code == 201, response.text
    return response.json()["id"]


def upload_headers(name: str, uid: str = "alice", length: int | None = None) -> dict[str, str]:
    headers = as_user(uid) | STREAM | {"X-Bungalow-Filename": urllib.parse.quote(name, safe="")}
    if length is not None:
        headers["Content-Length"] = str(length)
    return headers


async def put_file(
    client: httpx.AsyncClient,
    project_id: str,
    data: bytes | AsyncIterator[bytes],
    name: str = "notes.md",
    *,
    uid: str = "alice",
    folder_id: str | None = None,
    on_conflict: str | None = None,
    length: int | None = None,
) -> httpx.Response:
    params = {}
    if folder_id is not None:
        params["folder_id"] = folder_id
    if on_conflict is not None:
        params["on_conflict"] = on_conflict
    return await client.post(
        f"/api/projects/{project_id}/files",
        content=data,
        params=params,
        headers=upload_headers(name, uid, length),
    )


async def put_limits(client: httpx.AsyncClient, **values: int) -> None:
    response = await client.put("/api/admin/settings", json=values, headers=as_admin())
    assert response.status_code == 200, response.text


async def query(app: FastAPI, sql: str, *params: Any) -> list[tuple[Any, ...]]:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute(sql, params)
        return [tuple(row) for row in await cursor.fetchall()]
    finally:
        await db.close()


async def execute(app: FastAPI, sql: str, *params: Any) -> None:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(sql, params)
        await db.commit()
    finally:
        await db.close()


async def add_folder(
    app: FastAPI, project_id: str, name: str, uid: str = "alice", parent: str | None = None
) -> str:
    folder_id = filestore.new_id()
    await execute(
        app,
        "INSERT INTO project_entries (id, project_id, owner_uid, parent_id, kind, name, name_key,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, 'folder', ?, ?, 't', 't')",
        folder_id,
        project_id,
        uid,
        parent,
        name,
        filestore.name_key(name),
    )
    return folder_id


def blob_files(app: FastAPI) -> set[str]:
    root = app.state.settings.data_dir / "project-files" / "blobs"
    return {path.name for path in root.glob("*/*")} if root.exists() else set()


def part_files(app: FastAPI) -> list[Path]:
    root = app.state.settings.data_dir / "project-files" / "incoming"
    return list(root.glob("*.part")) if root.exists() else []


async def assert_consistent(app: FastAPI) -> None:
    """Every blob row has its file and every blob file its row; nothing in
    flight; and every version's code-validated fields hold known values."""
    rows = {row[0] for row in await query(app, "SELECT id FROM file_blobs")}
    assert rows == blob_files(app)
    for reader, note, action in await query(
        app, "SELECT reader, reader_note, action FROM project_file_versions"
    ):
        assert reader in filestore.READERS
        assert note is None or note in filestore.READER_NOTES
        assert action in filestore.ACTIONS
    assert part_files(app) == []
    assert app.state.store_uploads == {}
    assert app.state.store_live == set()


async def never(*_: object) -> AsyncIterator[bytes]:
    raise AssertionError("the body was read")
    yield b""  # pragma: no cover


# --- the happy path ----------------------------------------------------------


async def test_an_upload_stores_its_bytes_and_rows(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    before = (await query(app, "SELECT updated_at FROM projects"))[0][0]
    data = "# Caf\u00e9 \u2713\n".encode()
    name = "Caf\u00e9 \u2713.md"
    response = await put_file(client, project_id, data, name)
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["outcome"], body["deduped"]) == ("created", False)
    entry = body["entry"]
    assert entry["kind"] == "file" and entry["name"] == name and entry["parent_id"] is None
    assert (entry["size"], entry["version_count"]) == (len(data), 1)
    latest = entry["latest"]
    assert {k: latest[k] for k in ("number", "size", "action", "reader", "format")} == {
        "number": 1,
        "size": len(data),
        "action": "uploaded",
        "reader": "text",
        "format": "Text",
    }
    assert (latest["text_encoding"], latest["text_chars"]) == ("utf-8", len(data.decode()))
    assert (latest["same_as_current"], latest["frees_bytes"]) == (True, 0)
    (blob_id, sha, size), = await query(app, "SELECT id, sha256, size FROM file_blobs")
    assert (sha, size) == (hashlib.sha256(data).hexdigest(), len(data))
    assert filestore.blob_path(app.state.settings.data_dir, blob_id).read_bytes() == data
    (reader_rev, action), = await query(
        app, "SELECT reader_rev, action FROM project_file_versions"
    )
    assert (reader_rev, action) == (filestore.READER_REV, "uploaded")
    assert (await query(app, "SELECT updated_at FROM projects"))[0][0] > before
    await assert_consistent(app)
    # Into a folder.
    folder_id = await add_folder(app, project_id, "docs")
    inside = await put_file(client, project_id, b"x", "a.txt", folder_id=folder_id)
    assert inside.status_code == 201, inside.text
    assert inside.json()["entry"]["parent_id"] == folder_id


async def test_the_reader_fields_reach_the_row(app: FastAPI, client: httpx.AsyncClient) -> None:
    import io
    import zipfile

    from conftest import png_bytes

    project_id = await new_project(client)
    image = (await put_file(client, project_id, png_bytes((7, 5)), "p.png")).json()["entry"]
    assert {k: image["latest"][k] for k in ("reader", "format", "image_width", "image_height")} == {
        "reader": "image",
        "format": "PNG",
        "image_width": 7,
        "image_height": 5,
    }
    pdf = (await put_file(client, project_id, simple_pdf(2), "r.pdf")).json()["entry"]
    assert (pdf["latest"]["reader"], pdf["latest"]["format"]) == ("pdf", "PDF")
    assert pdf["latest"]["pdf_pages"] is None  # completed by the first preview
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", "<w/>")
    office = (await put_file(client, project_id, buffer.getvalue(), "a.docx")).json()["entry"]
    assert (office["latest"]["reader"], office["latest"]["reader_note"]) == ("stored", "office")
    assert office["latest"]["format"] == "DOCX"
    await assert_consistent(app)


async def test_the_rename_lands_before_any_transaction(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bytes reach their blob path while no writer holds the database:
    a fresh connection can take the write lock at once, and no row names
    the blob yet."""
    project_id = await new_project(client)
    db_file = db_path(app.state.settings.data_dir)
    real = filestore.os.replace
    seen: list[tuple[bool, int]] = []

    def watched(source: Any, target: Any) -> None:
        if "blobs" in str(target):
            probe = sqlite3.connect(db_file, timeout=0)
            try:
                probe.execute("BEGIN IMMEDIATE")
                probe.rollback()
                free = True
            except sqlite3.OperationalError:
                free = False
            rows = probe.execute(
                "SELECT COUNT(*) FROM file_blobs WHERE id = ?", (Path(target).name,)
            ).fetchone()[0]
            probe.close()
            seen.append((free, rows))
        real(source, target)

    monkeypatch.setattr(filestore.os, "replace", watched)
    assert (await put_file(client, project_id, b"hello")).status_code == 201
    assert seen == [(True, 0)]


async def test_storage_reports_the_persons_own_figures(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    assert (await put_file(client, project_id, b"x" * 1000)).status_code == 201
    response = await client.get("/api/storage", headers=as_user("alice"))
    assert response.json() == {
        "used_bytes": 1000,
        "quota_bytes": 10240 * MIB,
        "file_max_bytes": 1024 * MIB,
        "low_disk": False,
        "person_entries": 1,
        "person_entries_max": filestore.ENTRIES_PER_PERSON_MAX,
        "project_entries_max": filestore.ENTRIES_PER_PROJECT_MAX,
        "depth_max": filestore.DEPTH_MAX,
        "batch_max": filestore.BATCH_MAX,
    }
    bob = (await client.get("/api/storage", headers=as_user("bob"))).json()
    assert (bob["used_bytes"], bob["person_entries"]) == (0, 0)


# --- refusals before the body ------------------------------------------------


async def test_names_are_checked_before_the_body(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    url = f"/api/projects/{project_id}/files"
    for raw, reason in (
        ("", "empty"),
        ("%FF%FE", "bad_character"),
        ("caf\u00e9".encode("latin-1"), "bad_character"),  # raw, not percent-encoded
        ("a%2Fb", "slash"),
        ("..", "dot"),
        ("%E2%80%8B", "invisible"),
        ("x" * 256, "too_long"),
    ):
        headers: dict[str, str | bytes] = as_user("alice") | STREAM | {"Content-Length": "5"}
        headers["X-Bungalow-Filename"] = raw
        response = await client.post(url, content=never(), headers=headers)
        assert response.status_code == 422, raw
        assert response.json()["detail"]["error"] == "invalid_name"
        assert response.json()["detail"]["reason"] == reason, raw
        assert response.json()["detail"]["message"]
    assert part_files(app) == []


async def test_the_length_must_be_declared_and_within_the_cap(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    chunked = await put_file(client, project_id, never())  # no Content-Length
    assert chunked.status_code == 411
    assert chunked.json()["detail"]["error"] == "length_required"
    await put_limits(client, project_file_max_mb=1)
    over = await put_file(client, project_id, never(), length=MIB + 1)
    assert over.status_code == 413
    assert over.json()["detail"] == {
        "error": "file_too_large",
        "message": "This file is over the 1 MB limit per file.",
        "max_bytes": MIB,
    }
    assert (await put_file(client, project_id, b"x" * MIB)).status_code == 201
    await assert_consistent(app)


async def test_a_body_longer_or_shorter_than_declared_is_refused(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)

    async def body(data: bytes) -> AsyncIterator[bytes]:
        yield data

    for data, declared in ((b"x" * 10, 5), (b"x" * 5, 10)):
        response = await put_file(client, project_id, body(data), length=declared)
        assert response.status_code == 400, (data, declared)
        assert response.json()["detail"]["error"] == "length_mismatch"
    assert await query(app, "SELECT id FROM project_entries") == []
    await assert_consistent(app)
    assert (await put_file(client, project_id, b"fine")).status_code == 201  # slot released


async def test_a_stalled_upload_is_dropped(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(filestore, "UPLOAD_IDLE_TIMEOUT_S", 0.2)
    monkeypatch.setattr(filestore, "FLUSH_BYTES", 1)
    project_id = await new_project(client)

    async def stalls() -> AsyncIterator[bytes]:
        yield b"hello"
        await asyncio.sleep(0.6)
        yield b"world"

    response = await put_file(client, project_id, stalls(), length=10)
    assert response.status_code == 408
    assert response.json()["detail"]["error"] == "upload_stalled"
    await assert_consistent(app)


async def raw_post(
    app: FastAPI, path: str, headers: dict[str, str], messages: list[dict[str, Any]]
) -> tuple[int, dict[str, Any]]:
    """Drive the ASGI app directly, to send an ``http.disconnect`` mid-body."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
    }
    pending = list(messages)
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        await asyncio.sleep(0)
        return pending.pop(0) if pending else {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(body)


async def test_a_client_disconnect_is_a_quiet_400_and_leaves_nothing(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(filestore, "FLUSH_BYTES", 1)
    project_id = await new_project(client)
    status, body = await raw_post(
        app,
        f"/api/projects/{project_id}/files",
        upload_headers("a.txt", length=100),
        [
            {"type": "http.request", "body": b"x" * 40, "more_body": True},
            {"type": "http.disconnect"},
        ],
    )
    assert status == 400
    assert body["detail"]["error"] == "upload_aborted"
    await assert_consistent(app)


# --- cancellation ------------------------------------------------------------


async def test_a_request_cancelled_mid_stream_leaves_no_part(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(filestore, "FLUSH_BYTES", 1)
    project_id = await new_project(client)
    hold = asyncio.Event()

    async def held() -> AsyncIterator[bytes]:
        yield b"first chunk"
        await hold.wait()
        yield b"never"

    task = asyncio.create_task(put_file(client, project_id, held(), length=100))
    for _ in range(200):
        await asyncio.sleep(0.01)
        parts = part_files(app)
        if parts and parts[0].stat().st_size > 0:
            break
    assert part_files(app) and app.state.store_uploads
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)  # the fire-and-forget descriptor close
    await assert_consistent(app)
    assert await query(app, "SELECT id FROM project_entries") == []


async def test_a_request_cancelled_during_the_finalize_leaves_rows_and_file_together(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The finalize is a shielded task on its own connection: the request
    dies while the commit is under way, the commit lands anyway, and the
    blob's row and file end up together."""
    project_id = await new_project(client)
    real_commit = aiosqlite.Connection.commit
    armed = False
    entered = asyncio.Event()

    async def slow_commit(self: aiosqlite.Connection) -> None:
        if armed:
            entered.set()
            await self._execute(time.sleep, 0.3)
        await real_commit(self)

    monkeypatch.setattr(aiosqlite.Connection, "commit", slow_commit)

    async def body() -> AsyncIterator[bytes]:
        nonlocal armed
        yield b"payload"
        armed = True  # after the last chunk: the next commit is the finalize's

    task = asyncio.create_task(put_file(client, project_id, body(), length=7))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert app.state.finalizers
    await asyncio.gather(*list(app.state.finalizers))
    armed = False
    await assert_consistent(app)
    assert len(await query(app, "SELECT id FROM project_file_versions")) == 1
    assert len(blob_files(app)) == 1


async def test_a_finalize_whose_connection_fails_still_frees_the_slot(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The finalize's connection failing to open, or to close, still
    releases the person's slot and the live ids (or every later upload of
    theirs is 429 until a restart) — and bytes no row names are gone."""
    project_id = await new_project(client)
    real_connect = files_routes.connect
    failing: list[str] = ["open"]

    async def connect_then_fail(path: Path) -> aiosqlite.Connection:
        if failing == ["open"]:
            failing.clear()
            raise sqlite3.OperationalError("database is locked")
        conn = await real_connect(path)
        if failing == ["close"]:
            failing.clear()
            real_close = conn.close

            async def close_then_fail() -> None:
                await real_close()
                raise sqlite3.OperationalError("disk I/O error")

            conn.close = close_then_fail  # type: ignore[method-assign]
        return conn

    monkeypatch.setattr(files_routes, "connect", connect_then_fail)
    with pytest.raises(sqlite3.OperationalError):
        await put_file(client, project_id, b"lost", "a.txt")
    assert (app.state.store_uploads, app.state.store_live, blob_files(app)) == ({}, set(), set())
    failing.append("close")
    with pytest.raises(sqlite3.OperationalError):
        await put_file(client, project_id, b"kept", "b.txt")  # committed before the close
    assert (app.state.store_uploads, app.state.store_live) == ({}, set())
    assert (await put_file(client, project_id, b"next", "c.txt")).status_code == 201
    await assert_consistent(app)
    names = await query(app, "SELECT name FROM project_entries ORDER BY name")
    assert names == [("b.txt",), ("c.txt",)]


# --- dedup and heal ----------------------------------------------------------


async def test_a_lost_blob_is_healed_by_the_next_upload_of_its_bytes(
    app: FastAPI, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    project_id = await new_project(client)
    assert (await put_file(client, project_id, b"precious", "a.txt")).status_code == 201
    (blob_id, created), = await query(app, "SELECT id, created_at FROM file_blobs")
    path = filestore.blob_path(app.state.settings.data_dir, blob_id)
    path.unlink()
    with caplog.at_level(logging.WARNING, logger="bungalow"):
        response = await put_file(client, project_id, b"precious", "b.txt")
    assert response.status_code == 201, response.text
    assert response.json()["deduped"] is True
    assert path.read_bytes() == b"precious"
    assert await query(app, "SELECT id, created_at FROM file_blobs") == [(blob_id, created)]
    assert any(f"project blob healed uid=alice blob={blob_id}" in r.message for r in caplog.records)
    assert not any("precious" in r.getMessage() for r in caplog.records)
    await assert_consistent(app)


# --- quota and disk ----------------------------------------------------------


async def test_the_quota_is_checked_early_and_at_finalize(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    await put_limits(client, project_quota_mb=3)
    early = await put_file(client, project_id, never(), length=4 * MIB)
    assert early.status_code == 507
    detail = early.json()["detail"]
    assert {k: detail[k] for k in ("error", "used_bytes", "quota_bytes", "needed_bytes")} == {
        "error": "quota_exceeded",
        "used_bytes": 0,
        "quota_bytes": 3 * MIB,
        "needed_bytes": 4 * MIB,
    }
    # The declared size before dedup: what it may need, not what it will take.
    assert detail["message"] == "This file may need 4 MB, but only 3 MB of your 3 MB is left."
    first = b"a" * (1200 * 1024)
    assert (await put_file(client, project_id, first, "a.bin")).status_code == 201
    # Identical bytes inside the quota count once.
    again = await put_file(client, project_id, first, "copy.bin")
    assert again.status_code == 201 and again.json()["deduped"] is True
    storage = (await client.get("/api/storage", headers=as_user("alice"))).json()
    assert storage["used_bytes"] == len(first)
    # The early check sees nothing used; the finalize's conditional insert still refuses.
    real_used = filestore.used_bytes

    async def nothing_used(db: aiosqlite.Connection, uid: str) -> int:
        return 0

    monkeypatch.setattr(filestore, "used_bytes", nothing_used)
    late = await put_file(client, project_id, b"b" * (2000 * 1024), "b.bin")
    assert late.status_code == 507, late.text
    assert late.json()["detail"]["error"] == "quota_exceeded"
    monkeypatch.setattr(filestore, "used_bytes", real_used)
    assert len(await query(app, "SELECT id FROM file_blobs")) == 1
    await assert_consistent(app)
    # A lowered quota blocks new bytes.
    await put_limits(client, project_quota_mb=1)
    assert (await put_file(client, project_id, b"c", "c.bin")).status_code == 507


async def test_the_quota_is_per_person_and_an_exact_fit_passes(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """At finalize too: another person's bytes never count against mine,
    and an upload landing exactly on the quota is taken."""
    await put_limits(client, project_quota_mb=3)
    his = await new_project(client, "bob")
    hers = await new_project(client)
    assert (await put_file(client, his, b"b" * (2 * MIB), "b.bin", uid="bob")).status_code == 201
    assert (await put_file(client, hers, b"a" * (2 * MIB), "a.bin")).status_code == 201
    assert (await put_file(client, hers, b"c" * MIB, "c.bin")).status_code == 201
    storage = (await client.get("/api/storage", headers=as_user("alice"))).json()
    assert storage["used_bytes"] == storage["quota_bytes"] == 3 * MIB
    assert (await put_file(client, hers, b"d", "d.bin")).status_code == 507
    await assert_consistent(app)


async def test_low_disk_refuses_before_the_body(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    await put_limits(client, min_free_disk_mb=4096)
    disk(monkeypatch, 4 * GIB + 50)
    refused = await put_file(client, project_id, never(), length=100)
    assert refused.status_code == 507
    assert refused.json()["detail"]["error"] == "low_disk"
    assert (await put_file(client, project_id, b"x" * 50)).status_code == 201  # the control
    storage = (await client.get("/api/storage", headers=as_user("alice"))).json()
    assert storage["low_disk"] is False
    disk(monkeypatch, 4 * GIB - 1)
    assert (await client.get("/api/storage", headers=as_user("alice"))).json()["low_disk"] is True
    await assert_consistent(app)


async def test_low_disk_mid_stream_stops_the_upload(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    await put_limits(client, min_free_disk_mb=4096)
    free = [100 * GIB]
    disk(monkeypatch, free)
    monkeypatch.setattr(filestore, "FLUSH_BYTES", 256)
    monkeypatch.setattr(filestore, "CHECKPOINT_BYTES", 1024)

    async def body() -> AsyncIterator[bytes]:
        yield b"x" * 1024  # flushed, checkpointed, re-checked: still fine
        free[0] = 4 * GIB  # someone else filled the disk
        yield b"x" * 1024
        yield b"x" * 1024

    response = await put_file(client, project_id, body(), length=3072)
    assert response.status_code == 507
    assert response.json()["detail"]["error"] == "low_disk"
    await assert_consistent(app)


async def test_uploads_in_flight_are_reserved(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    await put_limits(client, min_free_disk_mb=4096)
    disk(monkeypatch, 4 * GIB + 1000)
    app.state.store_uploads["bob"] = filestore.UploadSlot("x", declared=900, received=0)
    refused = await put_file(client, project_id, never(), length=200)
    assert refused.status_code == 507 and refused.json()["detail"]["error"] == "low_disk"
    app.state.store_uploads["bob"].received = 900  # bob's bytes are on disk now
    assert (await put_file(client, project_id, b"x" * 200)).status_code == 201
    del app.state.store_uploads["bob"]


async def test_a_simple_attachment_is_refused_when_disk_is_low(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app, vision=True, context_length=131072)
    await put_limits(client, min_free_disk_mb=4096)
    fields = {"endpoint_id": "ep-1", "model": "test-model"}

    async def attach(data: bytes, name: str) -> httpx.Response:
        return await client.post(
            "/api/attachments",
            files={"file": (name, data, "application/octet-stream")},
            data=fields,
            headers=as_user("alice") | UPLOAD_HEADERS,
        )

    pdf = simple_pdf(1)
    disk(monkeypatch, 4 * GIB + 150)  # the file twice (with its margin) no longer fits
    for data, name in ((b"x" * 100, "a.txt"), (pdf, "r.pdf")):
        response = await attach(data, name)
        assert response.status_code == 507, name
        assert response.json()["detail"]["error"] == "low_disk"
    assert await query(app, "SELECT id FROM attachments") == []
    attachments_dir = app.state.settings.data_dir / "attachments"
    assert not attachments_dir.exists() or not any(attachments_dir.rglob("*.*"))
    disk(monkeypatch, 100 * GIB)
    assert (await attach(b"x" * 100, "a.txt")).status_code == 201
    assert (await attach(pdf, "r.pdf")).status_code == 201


async def test_the_suite_never_meets_the_hosts_free_disk(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """conftest's ``ample_disk`` stands in for the host: on a disk with 1 GB
    free, under the 4 GB floor, uploads still land."""
    real = os.statvfs

    def one_gib_free(path: Any) -> SimpleNamespace:
        found = real(path)
        free = GIB // found.f_frsize
        return SimpleNamespace(
            f_frsize=found.f_frsize, f_blocks=4 * free, f_bfree=free, f_bavail=free
        )

    monkeypatch.setattr(os, "statvfs", one_gib_free)
    project_id = await new_project(client)
    assert (await put_file(client, project_id, b"x" * 100)).status_code == 201
    await seed_model(app)
    await upload_attachment(client, b"hello", filename="a.txt")


# --- conflicts ---------------------------------------------------------------


async def test_conflict_policies(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    first = await put_file(client, project_id, b"one", "Notes.MD")
    assert first.status_code == 201
    entry_id = first.json()["entry"]["id"]
    asked = await put_file(client, project_id, b"two", "notes.md")  # the same name by its key
    assert asked.status_code == 409
    detail = asked.json()["detail"]
    assert detail["error"] == "name_conflict"
    assert (detail["existing"]["id"], detail["existing"]["size"]) == (entry_id, 3)
    replaced = await put_file(client, project_id, b"two", "notes.md", on_conflict="replace")
    assert replaced.status_code == 201
    body = replaced.json()
    assert (body["outcome"], body["entry"]["id"], body["entry"]["name"]) == (
        "replaced",
        entry_id,
        "Notes.MD",
    )
    assert (body["entry"]["version_count"], body["entry"]["latest"]["number"]) == (2, 2)
    assert body["entry"]["latest"]["action"] == "replaced"
    same = await put_file(client, project_id, b"two", "notes.md", on_conflict="replace")
    assert same.status_code == 200
    assert same.json()["outcome"] == "unchanged"
    assert same.json()["entry"]["version_count"] == 2
    kept = await put_file(client, project_id, b"three", "notes.md", on_conflict="keep_both")
    assert kept.status_code == 201
    assert (kept.json()["outcome"], kept.json()["entry"]["name"]) == ("kept_both", "notes (2).md")
    kept = await put_file(client, project_id, b"four", "notes.md", on_conflict="keep_both")
    assert kept.json()["entry"]["name"] == "notes (3).md"
    fresh = await put_file(client, project_id, b"five", "new.md", on_conflict="keep_both")
    assert (fresh.json()["outcome"], fresh.json()["entry"]["name"]) == ("created", "new.md")
    fresh = await put_file(client, project_id, b"six", "other.md", on_conflict="replace")
    assert (fresh.status_code, fresh.json()["outcome"]) == (201, "created")
    await add_folder(app, project_id, "docs")
    onto_folder = await put_file(client, project_id, b"x", "docs", on_conflict="replace")
    assert onto_folder.status_code == 409
    assert onto_folder.json()["detail"]["error"] == "kind_conflict"
    assert onto_folder.json()["detail"]["existing"]["kind"] == "folder"
    asked = await put_file(client, project_id, b"x", "Docs")
    assert asked.json()["detail"]["existing"]["kind"] == "folder"
    beside = await put_file(client, project_id, b"x", "docs", on_conflict="keep_both")
    assert beside.json()["entry"]["name"] == "docs (2)"
    skip = await put_file(client, project_id, b"x", "notes.md", on_conflict="skip")
    assert skip.status_code == 422
    await assert_consistent(app)


async def test_the_finalize_re_applies_the_policy_to_what_changed_meanwhile(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """A name taken, a replaced file deleted and a folder deleted while the
    body streams: each is judged at finalize, and refused bytes are unlinked."""
    project_id = await new_project(client)

    def body_then(action: Any, data: bytes) -> AsyncIterator[bytes]:
        async def body() -> AsyncIterator[bytes]:
            yield data
            await action()

        return body()

    async def take_the_name() -> None:
        await add_folder(app, project_id, "NOTES.md")

    taken = await put_file(client, project_id, body_then(take_the_name, b"one"), length=3)
    assert taken.status_code == 409
    assert taken.json()["detail"]["error"] == "name_conflict"
    assert blob_files(app) == set()
    await assert_consistent(app)

    existing = await put_file(client, project_id, b"old", "a.txt")
    entry_id = existing.json()["entry"]["id"]

    async def delete_it() -> None:
        await execute(app, "DELETE FROM project_entries WHERE id = ?", entry_id)

    recreated = await put_file(
        client, project_id, body_then(delete_it, b"two"), "a.txt", on_conflict="replace", length=3
    )
    assert recreated.status_code == 201
    assert recreated.json()["outcome"] == "created"
    assert recreated.json()["entry"]["id"] != entry_id

    folder_id = await add_folder(app, project_id, "docs")

    async def delete_folder() -> None:
        await execute(app, "DELETE FROM project_entries WHERE id = ?", folder_id)

    gone = await put_file(
        client,
        project_id,
        body_then(delete_folder, b"three"),
        "b.txt",
        folder_id=folder_id,
        length=5,
    )
    assert gone.status_code == 404
    assert gone.json()["detail"] == "folder not found"
    # "old" (its version detached by the raw delete) and "two"; "three" is gone.
    assert len(blob_files(app)) == 2
    await assert_consistent(app)


async def test_a_finalize_follows_a_moved_folder_and_404s_into_a_merged_away_one(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """The finalize re-checks its folder by id: a folder moved while the body
    streams takes the upload with it; one merged away (and so deleted) is
    404, and the bytes are unlinked."""
    project_id = await new_project(client)
    docs = await add_folder(app, project_id, "docs")
    dest = await add_folder(app, project_id, "dest")
    await add_folder(app, project_id, "Photos", parent=dest)
    photos = await add_folder(app, project_id, "photos")

    def moving(ids: list[str], **extra: Any) -> AsyncIterator[bytes]:
        async def body() -> AsyncIterator[bytes]:
            yield b"bytes"
            response = await client.post(
                f"/api/projects/{project_id}/entries/move",
                json={"ids": ids, "to": dest, **extra},
                headers=as_user("alice"),
            )
            assert response.status_code == 200, response.text

        return body()

    landed = await put_file(client, project_id, moving([docs]), "a.txt", folder_id=docs, length=5)
    assert landed.status_code == 201, landed.text
    assert landed.json()["entry"]["parent_id"] == docs
    assert await query(app, "SELECT parent_id FROM project_entries WHERE id = ?", docs) == [
        (dest,)
    ]
    blobs = blob_files(app)
    merged = moving([photos], on_conflict={"merge": "merge"})
    gone = await put_file(client, project_id, merged, "b.txt", folder_id=photos, length=5)
    assert (gone.status_code, gone.json()["detail"]) == (404, "folder not found")
    assert await query(app, "SELECT id FROM project_entries WHERE id = ?", photos) == []
    assert blob_files(app) == blobs
    await assert_consistent(app)


# --- upload slots ------------------------------------------------------------


async def test_one_upload_per_person_and_a_cap_app_wide(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice_project = await new_project(client)
    bob_project = await new_project(client, "bob")
    release = asyncio.Event()

    async def held() -> AsyncIterator[bytes]:
        yield b"hel"
        await release.wait()
        yield b"lo"

    first = asyncio.create_task(put_file(client, alice_project, held(), "a.txt", length=5))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if "alice" in app.state.store_uploads:
            break
    second = await put_file(client, alice_project, never(), "b.txt", length=5)
    assert second.status_code == 429
    assert second.headers["retry-after"] == "5"
    assert second.json()["detail"]["error"] == "uploads_busy"
    assert (await put_file(client, bob_project, b"bob's", "c.txt", uid="bob")).status_code == 201
    monkeypatch.setattr(filestore, "STORE_UPLOAD_CONCURRENCY", 1)
    busy = await put_file(client, bob_project, never(), "d.txt", uid="bob", length=5)
    assert busy.status_code == 429
    storage = (await client.get("/api/storage", headers=as_user("alice"))).json()
    assert "busy" not in storage
    release.set()
    assert (await first).status_code == 201
    assert (await put_file(client, alice_project, b"hello", "b.txt")).status_code == 201
    await assert_consistent(app)


# --- row caps ----------------------------------------------------------------


async def test_entry_and_version_caps(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    other_project = await new_project(client, name="Other")
    monkeypatch.setattr(filestore, "ENTRIES_PER_PROJECT_MAX", 2)
    for name in ("a", "b"):
        assert (await put_file(client, project_id, name.encode(), name)).status_code == 201
    full = await put_file(client, project_id, never(), "c", length=1)
    assert full.status_code == 422
    assert full.json()["detail"] | {"message": ""} == {
        "error": "too_many_entries",
        "message": "",
        "max": 2,
        "scope": "project",
    }
    replace = await put_file(client, project_id, b"a2", "a", on_conflict="replace")
    assert replace.status_code == 201  # a new version is not a new entry
    monkeypatch.setattr(filestore, "ENTRIES_PER_PROJECT_MAX", 100)
    monkeypatch.setattr(filestore, "ENTRIES_PER_PERSON_MAX", 2)
    person = await put_file(client, other_project, never(), "c", length=1)
    assert person.json()["detail"]["scope"] == "person"
    monkeypatch.setattr(filestore, "ENTRIES_PER_PERSON_MAX", 100)
    monkeypatch.setattr(filestore, "VERSIONS_PER_FILE_MAX", 2)
    file_cap = await put_file(client, project_id, never(), "a", on_conflict="replace", length=1)
    assert file_cap.status_code == 422
    assert (file_cap.json()["detail"]["error"], file_cap.json()["detail"]["scope"]) == (
        "too_many_versions",
        "file",
    )
    monkeypatch.setattr(filestore, "VERSIONS_PER_FILE_MAX", 100)
    monkeypatch.setattr(filestore, "VERSIONS_PER_PERSON_MAX", 3)
    person_versions = await put_file(client, other_project, never(), "z", length=1)
    assert person_versions.json()["detail"]["scope"] == "person"
    await assert_consistent(app)


async def test_the_finalize_re_applies_the_entry_cap(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    monkeypatch.setattr(filestore, "ENTRIES_PER_PROJECT_MAX", 2)
    assert (await put_file(client, project_id, b"a", "a")).status_code == 201

    async def body() -> AsyncIterator[bytes]:
        yield b"late"
        await add_folder(app, project_id, "made meanwhile")

    response = await put_file(client, project_id, body(), "b", length=4)
    assert response.status_code == 422
    assert response.json()["detail"]["scope"] == "project"
    assert len(blob_files(app)) == 1
    await assert_consistent(app)


# --- memory and the WAL ------------------------------------------------------


async def test_a_large_upload_streams_without_buffering(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """64 MiB of text (decoded all the way: the classifier's worst case)
    holds a few MiB at peak, and reaches the disk while it streams."""
    project_id = await new_project(client)
    chunk = b"a" * 65536
    count = 1024
    before_last: list[int] = []

    async def body() -> AsyncIterator[bytes]:
        for index in range(count):
            if index == count - 1:
                before_last.append(sum(p.stat().st_size for p in part_files(app)))
            yield chunk

    tracemalloc.start()
    try:
        response = await put_file(client, project_id, body(), "big.txt", length=count * len(chunk))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert response.status_code == 201, response.text
    assert response.json()["entry"]["latest"]["text_chars"] == count * len(chunk)
    assert peak < 8 * MIB, peak
    assert before_last[0] >= 60 * MIB  # on disk before the body ended
    await assert_consistent(app)


def checkpoint(db_file: Path) -> int:
    conn = sqlite3.connect(db_file, timeout=0.2)
    try:
        return conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    finally:
        conn.close()


async def test_a_stalled_upload_holds_no_read_snapshot(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """The request's connection lives as long as the stream; no statement
    it ran before the body may keep a read snapshot, or a WAL checkpoint
    would wait out a forty-minute upload. The control holds one."""
    project_id = await new_project(client)
    await new_project(client, "bob")  # two user rows for the control's open cursor
    db_file = db_path(app.state.settings.data_dir)
    release = asyncio.Event()

    async def held() -> AsyncIterator[bytes]:
        yield b"hel"
        await release.wait()
        yield b"lo"

    task = asyncio.create_task(put_file(client, project_id, held(), length=5))
    try:
        for _ in range(200):
            await asyncio.sleep(0.01)
            if part_files(app):
                break
        assert part_files(app) and app.state.store_uploads  # the upload is mid-stream
        await execute(app, "UPDATE projects SET name = 'Renamed' WHERE id = ?", project_id)
        assert checkpoint(db_file) == 0
        reader = sqlite3.connect(db_file)
        cursor = reader.execute("SELECT uid FROM users")
        cursor.fetchone()  # a statement left open: a read snapshot held
        await execute(app, "UPDATE projects SET name = 'Again' WHERE id = ?", project_id)
        assert checkpoint(db_file) == 1
        reader.close()
    finally:
        release.set()
    assert (await task).status_code == 201


async def test_a_project_deleted_mid_upload_leaves_nothing_behind(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)

    async def body() -> AsyncIterator[bytes]:
        yield b"payload"
        deleted = await client.delete(
            f"/api/projects/{project_id}",
            headers=as_user("alice") | {"Content-Type": "application/json"},
        )
        assert deleted.status_code == 204

    response = await put_file(client, project_id, body(), length=7)
    assert response.status_code == 404
    assert response.json()["detail"] == "project not found"
    await assert_consistent(app)
    assert blob_files(app) == set()


async def test_shutdown_waits_for_a_finalize_still_committing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """uvicorn cancels the request at its graceful timeout; the lifespan
    exit then waits (bounded) for the finalize it left committing."""
    from conftest import make_settings, set_project_mode
    from fake_openai import FakeOpenAI

    from bungalow.main import create_app

    real_commit = aiosqlite.Connection.commit
    armed = False
    entered = asyncio.Event()

    async def slow_commit(self: aiosqlite.Connection) -> None:
        if armed:
            entered.set()
            await self._execute(time.sleep, 0.3)
        await real_commit(self)

    monkeypatch.setattr(aiosqlite.Connection, "commit", slow_commit)

    async def body() -> AsyncIterator[bytes]:
        nonlocal armed
        yield b"payload"
        armed = True

    application = create_app(
        make_settings(tmp_path / "data"), transport=FakeOpenAI(models=[]).transport
    )
    async with application.router.lifespan_context(application):
        await set_project_mode(application, True)
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            project_id = await new_project(c)
            request = asyncio.create_task(put_file(c, project_id, body(), length=7))
            await asyncio.wait_for(entered.wait(), 5)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            (finalize,) = application.state.finalizers
            assert not finalize.done()
    assert finalize.done() and not finalize.cancelled()
    armed = False
    assert len(await query(application, "SELECT id FROM project_file_versions")) == 1
