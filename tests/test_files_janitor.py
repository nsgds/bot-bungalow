"""M9.2a: the janitor's project-store jobs — stale ``.part`` uploads and
``write_file``'s crash leftovers, blob files no row names (the grace period,
the live ids, and the brake that stops a lost or restored database from
wiping the store), the preview cache (orphans, scratch, idle renditions, its
measured size, its budget), the operator's ``orphans`` command, the wiring
through the lifespan — and the pin that the store and cache sweeps never
write the database."""

import asyncio
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import as_admin, make_settings
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_attachments import wait_until
from test_files_upload import new_project, put_file, query

from bungalow import attachments, filestore
from bungalow.db import connect, db_path, run_migrations
from bungalow.main import create_app

HOUR = 3600
DAY = 24 * HOUR


def age(path: Path, seconds: float) -> None:
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp), follow_symlinks=False)


def plant_blob(data_dir: Path, age_s: float, data: bytes = b"blob") -> str:
    blob_id = filestore.new_id()
    path = filestore.blob_path(data_dir, blob_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    age(path, age_s)
    return blob_id


def plant_part(data_dir: Path, age_s: float, name: str | None = None) -> Path:
    root = data_dir / filestore.STORE_DIR / "incoming"
    root.mkdir(parents=True, exist_ok=True)
    path = root / (name or f"{filestore.new_id()}.part")
    path.write_bytes(b"partial")
    age(path, age_s)
    return path


async def add_blob_rows(data_dir: Path, blob_ids: list[str], uid: str = "alice") -> None:
    conn = await connect(db_path(data_dir))
    try:
        await conn.execute(
            "INSERT OR IGNORE INTO users (uid, username, is_seen_admin, last_seen)"
            " VALUES (?, ?, 0, 't')",
            (uid, uid),
        )
        await conn.executemany(
            "INSERT INTO file_blobs (id, owner_uid, sha256, size, created_at)"
            " VALUES (?, ?, ?, 4, 't')",
            [(blob_id, uid, blob_id) for blob_id in blob_ids],
        )
        await conn.commit()
    finally:
        await conn.close()


def fresh_state() -> dict[str, Any]:
    return {"brake": False, "cache_bytes": 0, "swept_at": None}


@pytest.fixture
async def conn(app: FastAPI) -> AsyncIterator[aiosqlite.Connection]:
    """A connection for driving the sweeps by hand, once the app's own
    startup sweep is over (it would race the files a test plants)."""
    await wait_until(lambda: app.state.store_janitor["swept_at"] is not None)
    connection = await connect(db_path(app.state.settings.data_dir))
    try:
        yield connection
    finally:
        await connection.close()


# --- in-flight leftovers -----------------------------------------------------------


async def test_stale_parts_go_and_young_or_live_ones_stay(
    app: FastAPI, conn: aiosqlite.Connection
) -> None:
    data_dir = app.state.settings.data_dir
    stale = plant_part(data_dir, 2 * HOUR)
    young = plant_part(data_dir, 60)
    live = plant_part(data_dir, 2 * HOUR)
    stranger = plant_part(data_dir, 2 * HOUR, name="notes.part")
    await filestore.sweep_store(conn, data_dir, {live.name.removesuffix(".part")}, fresh_state())
    assert not stale.exists()
    assert young.exists() and live.exists() and stranger.exists()


def test_write_file_leftovers_go_once_old(tmp_path: Path) -> None:
    stored = attachments.write_file(tmp_path, "attachments/alice/a.txt", b"kept")
    old = stored.with_name(".b.txt.part")
    old.write_bytes(b"half")
    age(old, 2 * HOUR)
    young = stored.with_name(".c.txt.part")
    young.write_bytes(b"half")
    age(stored, 2 * HOUR)
    assert attachments.sweep_partials(tmp_path, filestore.PART_TTL_S) == {"count": 1, "bytes": 4}
    assert not old.exists()
    assert young.exists() and stored.exists()


def test_a_sealed_render_scratch_folder_goes_once_old(tmp_path: Path) -> None:
    stored = attachments.write_file(tmp_path, "attachments/alice/a.pdf", b"kept")
    old = stored.with_name(".tmp-old")
    (old / "nested").mkdir(parents=True)
    (old / "nested" / "page-1.png").write_bytes(b"pg")
    (old / "page-2.png").write_bytes(b"pg2")
    age(old, 2 * HOUR)
    young = stored.with_name(".tmp-young")
    young.mkdir()
    (young / "page-1.png").write_bytes(b"pg")
    stray = stored.with_name(".tmp-file")
    stray.write_bytes(b"f")
    age(stray, 2 * HOUR)
    assert attachments.sweep_partials(tmp_path, filestore.PART_TTL_S) == {"count": 2, "bytes": 5}
    assert not old.exists()
    assert young.exists() and stray.exists() and stored.exists()


# --- row-less blobs and the brake ---------------------------------------------------


async def test_a_rowless_blob_goes_after_the_grace_unless_young_or_live(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    assert (await put_file(client, project_id, b"kept", "k.txt")).status_code == 201
    ((kept_id,),) = await query(app, "SELECT id FROM file_blobs")
    age(filestore.blob_path(data_dir, kept_id), DAY)
    orphan = plant_blob(data_dir, 2 * HOUR)
    preview = filestore.preview_dir(data_dir, orphan)
    preview.mkdir(parents=True)
    (preview / "image-2048.png").write_bytes(b"p")
    young = plant_blob(data_dir, 60)
    live = plant_blob(data_dir, 2 * HOUR)
    stray = filestore.blob_path(data_dir, kept_id).parent / "not-a-blob"
    stray.write_bytes(b"?")
    age(stray, DAY)
    state = fresh_state()
    await filestore.sweep_store(conn, data_dir, {live}, state)
    assert state["brake"] is False
    assert not filestore.blob_path(data_dir, orphan).exists()
    assert not preview.exists()
    for blob_id in (kept_id, young, live):
        assert filestore.blob_path(data_dir, blob_id).exists()
    assert stray.exists()


async def test_the_brake_holds_when_too_many_blobs_have_no_row(
    app: FastAPI, conn: aiosqlite.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    data_dir = app.state.settings.data_dir
    with_rows = [plant_blob(data_dir, DAY) for _ in range(49)]
    await add_blob_rows(data_dir, with_rows)
    orphans = [plant_blob(data_dir, DAY) for _ in range(21)]  # 21 of 70: 30 %
    state = fresh_state()
    with caplog.at_level(logging.WARNING, logger="bungalow"):
        await filestore.sweep_store(conn, data_dir, set(), state)
    assert state["brake"] is True
    assert all(filestore.blob_path(data_dir, blob_id).exists() for blob_id in orphans)
    assert any("janitor paused: 21 of 70" in r.getMessage() for r in caplog.records)
    # Twenty is not past the minimum: they go, and the brake lifts.
    await add_blob_rows(data_dir, [orphans.pop()])
    await filestore.sweep_store(conn, data_dir, set(), state)
    assert state["brake"] is False
    assert not any(filestore.blob_path(data_dir, blob_id).exists() for blob_id in orphans)


async def test_the_brake_holds_on_a_small_fraction_only_past_the_minimum(
    app: FastAPI, conn: aiosqlite.Connection
) -> None:
    data_dir = app.state.settings.data_dir
    with_rows = [plant_blob(data_dir, DAY) for _ in range(79)]
    await add_blob_rows(data_dir, with_rows)
    orphans = [plant_blob(data_dir, DAY) for _ in range(21)]  # 21 of 100: under 25 %
    state = fresh_state()
    await filestore.sweep_store(conn, data_dir, set(), state)
    assert state["brake"] is False
    assert not any(filestore.blob_path(data_dir, blob_id).exists() for blob_id in orphans)
    assert all(filestore.blob_path(data_dir, blob_id).exists() for blob_id in with_rows)


async def test_the_brake_holds_when_the_table_is_empty(
    app: FastAPI, conn: aiosqlite.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """A lost or recreated database: one old blob file and no rows at all
    is enough to stop the janitor."""
    data_dir = app.state.settings.data_dir
    lone = plant_blob(data_dir, 30 * DAY)
    state = fresh_state()
    with caplog.at_level(logging.WARNING, logger="bungalow"):
        await filestore.sweep_store(conn, data_dir, set(), state)
    assert state["brake"] is True
    assert filestore.blob_path(data_dir, lone).exists()
    assert any("janitor paused" in r.getMessage() for r in caplog.records)


# --- the operator command ----------------------------------------------------------


def test_the_orphans_command_counts_and_deletes_past_the_brake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    asyncio.run(run_migrations(db_path(data_dir)))
    monkeypatch.setenv("BUNGALOW_DATA_DIR", str(data_dir))
    orphans = [plant_blob(data_dir, DAY, b"x" * 10) for _ in range(3)]
    young = plant_blob(data_dir, 60)

    async def sweep() -> dict[str, Any]:
        state = fresh_state()
        conn = await connect(db_path(data_dir))
        try:
            await filestore.sweep_store(conn, data_dir, set(), state)
        finally:
            await conn.close()
        return state

    assert asyncio.run(sweep())["brake"] is True  # an empty table: the janitor won't

    def run(*argv: str) -> str:
        assert filestore.main(list(argv)) == 0
        return capsys.readouterr().out

    assert run("orphans").startswith("3 blob file(s) with no database row")
    assert "30 bytes" in run("orphans")
    assert all(filestore.blob_path(data_dir, blob_id).exists() for blob_id in orphans)
    assert "deleted 3" in run("orphans", "--delete")
    assert not any(filestore.blob_path(data_dir, blob_id).exists() for blob_id in orphans)
    assert filestore.blob_path(data_dir, young).exists()
    assert run("orphans").startswith("0 blob file(s)")


def test_the_orphans_command_runs_as_a_module(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    asyncio.run(run_migrations(db_path(data_dir)))
    plant_blob(data_dir, DAY)
    result = subprocess.run(
        [sys.executable, "-m", "bungalow.filestore", "orphans"],
        env={**os.environ, "BUNGALOW_DATA_DIR": str(data_dir)},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert result.stdout.startswith("1 blob file(s) with no database row")


# --- the preview cache -------------------------------------------------------------


async def test_the_cache_sweep_removes_orphans_scratch_and_idle_renditions(
    app: FastAPI, conn: aiosqlite.Connection
) -> None:
    data_dir = app.state.settings.data_dir
    kept = [plant_blob(data_dir, 60) for _ in range(2)]
    await add_blob_rows(data_dir, kept)
    orphan = filestore.preview_dir(data_dir, filestore.new_id())
    orphan.mkdir(parents=True)
    (orphan / "image-2048.png").write_bytes(b"o" * 7)
    one = filestore.preview_dir(data_dir, kept[0])
    one.mkdir(parents=True)
    fresh_image = one / "image-2048.png"
    fresh_image.write_bytes(b"i" * 11)
    old_scratch = one / f".tmp-{filestore.new_id()}"
    old_scratch.mkdir()
    (old_scratch / "page-0001.png").write_bytes(b"s")
    age(old_scratch, 2 * HOUR)
    young_scratch = one / f".tmp-{filestore.new_id()}"
    young_scratch.write_bytes(b"y" * 3)
    idle_set = one / "pdf-2048-20"
    idle_set.mkdir()
    (idle_set / "page-0001.png").write_bytes(b"p")
    (idle_set / "meta.json").write_text(json.dumps({"pages": 1, "total": 1}))
    age(idle_set / "meta.json", 31 * DAY)
    two = filestore.preview_dir(data_dir, kept[1])
    two.mkdir(parents=True)
    idle_image = two / "image-2048.jpg"
    idle_image.write_bytes(b"j")
    age(idle_image, 31 * DAY)
    used_set = two / "pdf-2048-4"
    used_set.mkdir()
    (used_set / "page-0001.png").write_bytes(b"q" * 5)
    (used_set / "meta.json").write_text("{}")
    age(used_set, 31 * DAY)  # the directory is old, its meta.json is not
    broken_set = two / "pdf-1024-4"
    broken_set.mkdir()
    age(broken_set, 31 * DAY)  # no meta.json: judged by the directory
    state = fresh_state()
    await filestore.sweep_cache(conn, data_dir, state)
    assert not orphan.exists()
    assert not old_scratch.exists() and not idle_set.exists() and not idle_image.exists()
    assert not broken_set.exists()
    assert fresh_image.exists() and young_scratch.exists() and used_set.exists()
    assert state["cache_bytes"] == 11 + 3 + 5 + len("{}")


def plant_rendition(data_dir: Path, blob_id: str, name: str, size: int, age_s: float) -> Path:
    """An image copy (``image-…``) or a PDF set (``pdf-…``: one page and
    its ``meta.json``, ``size`` bytes in all), last used ``age_s`` ago."""
    directory = filestore.preview_dir(data_dir, blob_id)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    if name.startswith("pdf-"):
        path.mkdir()
        (path / "meta.json").write_bytes(b"{}")
        (path / "page-0001.png").write_bytes(b"p" * (size - 2))
        age(path / "meta.json", age_s)
    else:
        path.write_bytes(b"i" * size)
        age(path, age_s)
    return path


async def test_past_its_budget_the_cache_loses_its_least_recently_used_renditions(
    app: FastAPI, conn: aiosqlite.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over ``CACHE_BUDGET_BYTES`` the sweep evicts by last use — image
    copies and PDF sets alike — until under ``CACHE_EVICT_TO`` of it; the
    measurement it records restarts the preview routes' running figure."""
    data_dir = app.state.settings.data_dir
    blobs = [plant_blob(data_dir, 60) for _ in range(4)]
    await add_blob_rows(data_dir, blobs)
    oldest = plant_rendition(data_dir, blobs[0], "image-2048.png", 30, 5 * DAY)
    older = plant_rendition(data_dir, blobs[1], "pdf-2048-20", 40, 4 * DAY)
    newer = plant_rendition(data_dir, blobs[2], "image-2048.jpg", 30, 3 * DAY)
    newest = plant_rendition(data_dir, blobs[3], "pdf-2048-4", 30, DAY)
    monkeypatch.setattr(filestore, "CACHE_BUDGET_BYTES", 130)  # exactly full: nothing goes
    state = fresh_state() | {"cache_reckoned": 999}
    await filestore.sweep_cache(conn, data_dir, state)
    assert all(p.exists() for p in (oldest, older, newer, newest))
    assert state["cache_bytes"] == state["cache_reckoned"] == 130
    monkeypatch.setattr(filestore, "CACHE_BUDGET_BYTES", 100)  # evict down to 80
    await filestore.sweep_cache(conn, data_dir, state)
    assert not oldest.exists() and not older.exists()
    assert newer.exists() and newest.exists()
    assert state["cache_bytes"] == state["cache_reckoned"] == 60
    # The routes' pass alone: the same eviction, returning what it measured.
    monkeypatch.setattr(filestore, "CACHE_BUDGET_BYTES", 50)
    assert filestore.evict_cache(data_dir) == 30
    assert not newer.exists() and newest.exists()
    assert filestore.evict_cache(data_dir) == 30  # under the budget: nothing goes


def test_a_rendition_used_within_the_touch_interval_goes_only_past_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set being read is touched at most once per ``CACHE_TOUCH_S``, so it
    can look older than one merely made: what was used longer ago goes down
    to ``CACHE_EVICT_TO`` of the budget, a younger one only while the cache
    is still over the budget itself."""
    data_dir = tmp_path / "data"
    old = plant_rendition(data_dir, filestore.new_id(), "image-2048.png", 10, 2 * DAY)
    reading = plant_rendition(data_dir, filestore.new_id(), "pdf-2048-20", 60, HOUR / 2)
    made = plant_rendition(data_dir, filestore.new_id(), "image-2048.jpg", 30, 60)
    monkeypatch.setattr(filestore, "CACHE_BUDGET_BYTES", 99)
    assert filestore.evict_cache(data_dir) == 90  # over 80% of it, but under it
    assert not old.exists() and reading.exists() and made.exists()
    monkeypatch.setattr(filestore, "CACHE_BUDGET_BYTES", 89)  # nothing older left: the set goes
    assert filestore.evict_cache(data_dir) == 30
    assert not reading.exists() and made.exists()


# --- the store and cache sweeps only read ------------------------------------------


async def test_the_store_and_cache_sweeps_never_write_the_database(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    assert (await put_file(client, project_id, b"row", "r.txt")).status_code == 201
    orphan = plant_blob(data_dir, 2 * HOUR)
    stale = plant_part(data_dir, 2 * HOUR)
    preview = filestore.preview_dir(data_dir, filestore.new_id())
    preview.mkdir(parents=True)
    denied: list[tuple[Any, ...]] = []
    reads = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}

    def authorizer(action: int, *args: Any) -> int:
        if action in reads:
            return sqlite3.SQLITE_OK
        denied.append((action, *args))
        return sqlite3.SQLITE_DENY

    await conn.set_authorizer(authorizer)
    await filestore.sweep_store(conn, data_dir, set(), fresh_state())
    await filestore.sweep_cache(conn, data_dir, fresh_state())
    assert denied == []
    # They did their work — and the authorizer is live (the control).
    assert not filestore.blob_path(data_dir, orphan).exists()
    assert not stale.exists() and not preview.exists()
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        await conn.execute("UPDATE file_blobs SET size = size")
    assert denied


# --- the wiring ----------------------------------------------------------------------


async def test_the_lifespan_janitor_keeps_live_ids_and_reports_its_brake(
    tmp_path: Path, fake_openai: FakeOpenAI
) -> None:
    """The startup sweep, through ``create_app``: a stale ``.part`` goes
    unless its id is in ``store_live``; one old blob file with an empty
    table sets the brake, which the admin page shows."""
    settings = make_settings(tmp_path / "data")
    data_dir = settings.data_dir
    await run_migrations(db_path(data_dir))
    stale = plant_part(data_dir, 2 * HOUR)
    live = plant_part(data_dir, 2 * HOUR)
    lone = plant_blob(data_dir, 30 * DAY)
    application = create_app(settings, transport=fake_openai.transport)
    application.state.store_live.add(live.name.removesuffix(".part"))
    async with application.router.lifespan_context(application):
        state = application.state.store_janitor
        await wait_until(lambda: state["swept_at"] is not None)
        assert not stale.exists()
        assert live.exists()
        assert filestore.blob_path(data_dir, lone).exists()
        assert state["brake"] is True
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            report = (await client.get("/api/admin/settings", headers=as_admin())).json()
        assert report["storage"]["janitor_brake"] is True
