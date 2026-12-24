"""The janitor on the admin's disk page: Run cleanup now and its report
(count and bytes per job), the janitor lock (every admin action refused as
``busy`` while it is held, the hourly loop waiting for it), Clear preview
cache (a render in progress kept, one registered mid-clear too, young
scratch left, the figures reset), and the stray review (``not_paused``,
``all_strays`` — an empty table on its own too — ``changed`` on the count
or the size, a removal lifting the pause, an id in ``store_live`` never
counted)."""

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import as_admin, make_settings, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_attachments import insert_attachment, wait_until
from test_files_janitor import DAY, HOUR, add_blob_rows, age, plant_blob, plant_part
from test_files_upload import new_project, put_file, query

from bungalow import attachments, copies, filestore
from bungalow.db import db_path, run_migrations
from bungalow.main import create_app
from bungalow.routes import admin_disk
from bungalow.routes.admin_disk import BUSY, CLEANUP_RUNNING

NOT_PAUSED = {
    "error": "not_paused",
    "message": "The hourly cleanup isn't paused, so there's nothing to review.",
}
REPORT_KEYS = {
    "unsent_uploads",
    "partial_files",
    "abandoned_uploads",
    "strays_removed",
    "strays_held",
    "previews_removed",
    "previews_evicted",
    "copies_removed",
}


@pytest.fixture
async def swept(app: FastAPI) -> FastAPI:
    """The app once its startup sweep is over (it would race what a test plants)."""
    await wait_until(lambda: app.state.store_janitor["swept_at"] is not None)
    return app


async def post(client: httpx.AsyncClient, path: str, body: Any = None) -> httpx.Response:
    return await client.post(f"/api/admin/disk/{path}", json=body or {}, headers=as_admin())


def plant_preview(data_dir: Path, blob_id: str, size: int, age_s: float = 60) -> Path:
    directory = filestore.preview_dir(data_dir, blob_id)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "image-2048.png"
    path.write_bytes(b"p" * size)
    age(path, age_s)
    return directory


# --- Run cleanup now ------------------------------------------------------------------


async def test_run_now_reports_count_and_bytes_per_job(
    swept: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = swept
    data_dir = app.state.settings.data_dir
    await seed_model(app)
    project = await new_project(client)
    assert (await put_file(client, project, b"kept", "k.txt")).status_code == 201
    ((kept,),) = await query(app, "SELECT id FROM file_blobs")
    age(filestore.blob_path(data_dir, kept), DAY)
    await insert_attachment(data_dir, age_s=25 * HOUR)  # 7 bytes
    stored = attachments.write_file(data_dir, "attachments/alice/x.txt", b"kept")
    leftover = stored.with_name(".y.txt.part")
    leftover.write_bytes(b"half!")
    age(leftover, 2 * HOUR)
    plant_part(data_dir, 2 * HOUR)  # b"partial"
    stray = plant_blob(data_dir, 2 * HOUR, b"stray blob")
    orphan_preview = plant_preview(data_dir, filestore.new_id(), 11)
    plant_preview(data_dir, kept, 30, age_s=3 * DAY)  # least recently used: evicted
    fresh = plant_preview(data_dir, stray, 0)  # goes with its stray blob
    unused_copy = copies.copy_dir(data_dir, kept) / "image-2048.png"
    unused_copy.parent.mkdir(parents=True)
    unused_copy.write_bytes(b"c" * 13)
    age(unused_copy, 2 * HOUR)
    monkeypatch.setattr(filestore, "CACHE_BUDGET_BYTES", 20)
    response = await post(client, "janitor")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"report", "cache_bytes", "paused"}
    assert set(body["report"]) == REPORT_KEYS
    assert body["report"] == {
        "unsent_uploads": {"count": 1, "bytes": 7},
        "partial_files": {"count": 1, "bytes": len(b"half!")},
        "abandoned_uploads": {"count": 1, "bytes": len(b"partial")},
        "strays_removed": {"count": 1, "bytes": len(b"stray blob")},
        "strays_held": {"count": 0, "bytes": 0},
        "previews_removed": {"count": 1, "bytes": 11},
        "previews_evicted": {"count": 1, "bytes": 30},
        "copies_removed": {"count": 1, "bytes": 13},
    }
    assert (body["cache_bytes"], body["paused"]) == (0, False)
    assert not unused_copy.parent.exists()
    assert not orphan_preview.exists() and not fresh.exists()
    assert not filestore.blob_path(data_dir, stray).exists()
    assert filestore.blob_path(data_dir, kept).exists()
    # Nothing left: an empty report.
    again = (await post(client, "janitor")).json()["report"]
    assert all(line == {"count": 0, "bytes": 0} for line in again.values())


async def test_run_now_reports_what_the_brake_holds_back(
    swept: FastAPI, client: httpx.AsyncClient
) -> None:
    data_dir = swept.state.settings.data_dir
    lone = plant_blob(data_dir, 30 * DAY, b"no row")
    body = (await post(client, "janitor")).json()
    assert body["paused"] is True
    assert body["report"]["strays_held"] == {"count": 1, "bytes": len(b"no row")}
    assert body["report"]["strays_removed"] == {"count": 0, "bytes": 0}
    assert filestore.blob_path(data_dir, lone).exists()
    assert swept.state.store_janitor["strays"] == {"files": 1, "bytes": 6, "all_files": 1}


# --- the janitor lock -----------------------------------------------------------------

CLEANUP = {"mode": "simple", "uids": ["alice"], "cutoff": "2026-06-01T12:00:00Z", "count": 0}
ACTIONS: list[tuple[str, dict[str, Any]]] = [
    ("janitor", {}),
    ("cache/clear", {}),
    ("strays/delete", {"files": 0, "bytes": 0}),
    ("cleanup", CLEANUP),
]


async def test_every_admin_action_is_busy_while_the_janitor_holds_its_lock(
    swept: FastAPI, client: httpx.AsyncClient
) -> None:
    lock = swept.state.janitor_lock
    await lock.acquire()
    try:
        for path, body in ACTIONS:
            response = await post(client, path, body)
            assert (response.status_code, response.json()) == (409, {"detail": BUSY}), path
    finally:
        lock.release()
    cleanup_lock = swept.state.cleanup_lock
    await cleanup_lock.acquire()
    try:
        response = await post(client, *ACTIONS[-1])
        assert (response.status_code, response.json()) == (409, {"detail": CLEANUP_RUNNING})
    finally:
        cleanup_lock.release()
    # The control: free locks, and every action runs (the stray review isn't paused).
    for path, body in ACTIONS:
        response = await post(client, path, body)
        assert response.is_success or response.json()["detail"] == NOT_PAUSED, path
    assert not lock.locked() and not cleanup_lock.locked()


async def test_an_action_never_waits_behind_a_sweep_woken_for_the_lock() -> None:
    """The lock looks free the moment it is released, while the sweep woken
    for it hasn't run yet: an action then is refused, not queued behind it."""
    lock = asyncio.Lock()
    await lock.acquire()
    sweep = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)  # waiting for the lock
    lock.release()
    assert not lock.locked()
    assert await asyncio.wait_for(admin_disk._take(lock), 1) is False
    await sweep
    lock.release()
    assert await asyncio.wait_for(admin_disk._take(lock), 1) is True
    assert lock.locked()


async def test_the_hourly_loop_waits_for_the_lock(app: FastAPI) -> None:
    data_dir = app.state.settings.data_dir
    await wait_until(lambda: app.state.store_janitor["swept_at"] is not None)
    _, orphan = await insert_attachment(data_dir, age_s=0)
    lock = asyncio.Lock()
    await lock.acquire()
    state = attachments.janitor_state()
    task = asyncio.create_task(
        attachments.run_janitor(data_dir, state=state, lock=lock, interval_s=0.01, older_than_s=0)
    )
    try:
        await asyncio.sleep(0.2)
        assert orphan.exists() and state["swept_at"] is None
        lock.release()
        await wait_until(lambda: not orphan.exists())
        await wait_until(lambda: state["swept_at"] is not None)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_the_lifespan_janitor_takes_the_apps_lock(
    tmp_path: Path, fake_openai: FakeOpenAI
) -> None:
    settings = make_settings(tmp_path / "data")
    await run_migrations(db_path(settings.data_dir))
    stale = plant_part(settings.data_dir, 2 * HOUR)
    application = create_app(settings, transport=fake_openai.transport)
    await application.state.janitor_lock.acquire()
    async with application.router.lifespan_context(application):
        await asyncio.sleep(0.2)
        assert application.state.store_janitor["swept_at"] is None and stale.exists()
        application.state.janitor_lock.release()
        await wait_until(lambda: application.state.store_janitor["swept_at"] is not None)
        assert not stale.exists()


# --- Clear preview cache -----------------------------------------------------------


async def test_clearing_the_cache_keeps_a_render_in_progress_and_resets_the_figures(
    swept: FastAPI, client: httpx.AsyncClient
) -> None:
    app = swept
    data_dir = app.state.settings.data_dir
    idle, rendering = filestore.new_id(), filestore.new_id()
    gone = plant_preview(data_dir, idle, 40)
    (gone / "pdf-2048-20").mkdir()
    (gone / "pdf-2048-20" / "page-0001.png").write_bytes(b"q" * 9)
    kept = plant_preview(data_dir, rendering, 25)
    loose = data_dir / filestore.CACHE_DIR / "previews" / "not-a-blob"
    loose.write_bytes(b"?")
    janitor = app.state.store_janitor
    janitor.update(cache_bytes=999, cache_reckoned=999)
    stamped = janitor["cache_measured_at"]
    in_flight: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    app.state.renditions[("image", rendering, 2048)] = in_flight
    try:
        response = await post(client, "cache/clear")
    finally:
        del app.state.renditions[("image", rendering, 2048)]
        in_flight.cancel()
    assert response.status_code == 200, response.text
    assert response.json() == {"removed_bytes": 40 + 9 + 1, "cache_bytes": 25}
    assert list(gone.iterdir()) == [] and not loose.exists() and kept.exists()
    assert janitor["cache_bytes"] == janitor["cache_reckoned"] == 25
    assert janitor["cache_measured_at"] > stamped
    settings = (await client.get("/api/admin/settings", headers=as_admin())).json()
    assert settings["storage"]["cache_swept_at"] == janitor["cache_measured_at"]
    figures = (await client.get("/api/admin/disk", headers=as_admin())).json()["app"]
    assert (figures["cache_bytes"], figures["cache_measured_at"]) == (
        25,
        janitor["cache_measured_at"],
    )


async def test_clearing_the_cache_leaves_young_scratch_where_a_render_may_be_writing(
    swept: FastAPI, client: httpx.AsyncClient
) -> None:
    """A render that registers after its directory is checked still finds
    it there, with its scratch."""
    data_dir = swept.state.settings.data_dir
    directory = plant_preview(data_dir, filestore.new_id(), 30)
    young = filestore.new_pdf_scratch(data_dir, directory.name)
    (young / "page-0001.png").write_bytes(b"y" * 7)
    stale = directory / ".tmp-stale"
    stale.write_bytes(b"s" * 5)
    age(stale, filestore.PART_TTL_S + 60)
    response = await post(client, "cache/clear")
    assert response.json() == {"removed_bytes": 30 + 5, "cache_bytes": 7}
    assert list(directory.iterdir()) == [young]


async def test_a_render_registered_mid_clear_keeps_its_directory(
    swept: FastAPI, client: httpx.AsyncClient
) -> None:
    """The renders in progress are read under the cache lock, directory by
    directory, not before the clear starts."""
    app = swept
    data_dir = app.state.settings.data_dir
    other = plant_preview(data_dir, filestore.new_id(), 40)
    blob = filestore.new_id()
    older = plant_preview(data_dir, blob, 30) / "image-2048.png"
    key = ("pdf", blob, 2048, 20)
    in_flight: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    filestore._CACHE_LOCK.acquire()
    try:
        clearing = asyncio.create_task(post(client, "cache/clear"))
        await wait_until(app.state.janitor_lock.locked)
        app.state.renditions[key] = in_flight
        scratch = filestore.new_pdf_scratch(data_dir, blob)
        (scratch / "page-0001.png").write_bytes(b"r" * 10)
    finally:
        filestore._CACHE_LOCK.release()
    try:
        response = await asyncio.wait_for(clearing, 5)
    finally:
        del app.state.renditions[key]
        in_flight.cancel()
    assert response.json() == {"removed_bytes": 40, "cache_bytes": 30 + 10}
    assert (scratch / "page-0001.png").exists() and older.exists()
    assert list(other.iterdir()) == []


# --- the stray review -----------------------------------------------------------------


async def stage_pause(app: FastAPI, strays: int = 21, with_rows: int = 49) -> list[str]:
    """``strays`` blob files with no row beside ``with_rows`` that have
    one, and a sweep: over the brake's minimum and fraction, so it pauses."""
    data_dir = app.state.settings.data_dir
    await add_blob_rows(data_dir, [plant_blob(data_dir, DAY) for _ in range(with_rows)])
    orphans = [plant_blob(data_dir, DAY) for _ in range(strays)]
    await attachments._sweep_once(
        data_dir, attachments.ORPHAN_TTL_S, app.state.store_live, app.state.store_janitor
    )
    return orphans


async def test_the_stray_review_answers_only_while_paused(
    swept: FastAPI, client: httpx.AsyncClient
) -> None:
    response = await post(client, "strays/delete", {"files": 0, "bytes": 0})
    assert (response.status_code, response.json()) == (409, {"detail": NOT_PAUSED})
    figures = await client.get("/api/admin/disk/strays", headers=as_admin())
    assert figures.json() == {"paused": False, "files": 0, "bytes": 0, "all_files": 0}


async def test_a_confirmed_removal_lifts_the_pause_and_live_ids_never_count(
    swept: FastAPI, client: httpx.AsyncClient
) -> None:
    app = swept
    data_dir = app.state.settings.data_dir
    orphans = await stage_pause(app)
    janitor = app.state.store_janitor
    assert janitor["brake"] is True
    assert janitor["strays"] == {"files": 21, "bytes": 84, "all_files": 70}
    disk = (await client.get("/api/admin/disk", headers=as_admin())).json()["app"]
    assert (disk["janitor_brake"], disk["strays"]) == (True, janitor["strays"])
    # The confirmed number of files with another total size isn't what was confirmed.
    other_size = await post(client, "strays/delete", {"files": 21, "bytes": 85})
    assert (other_size.status_code, other_size.json()["detail"]["error"]) == (409, "changed")
    assert other_size.json()["detail"]["figures"] == {"files": 21, "bytes": 84, "all_files": 70}
    assert all(filestore.blob_path(data_dir, blob).exists() for blob in orphans)
    # One of them is an upload's just-placed blob: never counted, never removed.
    live = orphans.pop()
    app.state.store_live.add(live)
    try:
        figures = (await client.get("/api/admin/disk/strays", headers=as_admin())).json()
        assert figures == {"paused": True, "files": 20, "bytes": 80, "all_files": 70}
        stale = await post(client, "strays/delete", {"files": 21, "bytes": 84})
        assert stale.status_code == 409
        assert stale.json()["detail"]["error"] == "changed"
        assert stale.json()["detail"]["figures"] == {"files": 20, "bytes": 80, "all_files": 70}
        assert all(filestore.blob_path(data_dir, blob).exists() for blob in orphans)
        response = await post(client, "strays/delete", {"files": 20, "bytes": 80})
        assert response.status_code == 200, response.text
        assert response.json() == {"removed": 20, "bytes": 80}
        assert not any(filestore.blob_path(data_dir, blob).exists() for blob in orphans)
        assert filestore.blob_path(data_dir, live).exists()
        assert (janitor["brake"], janitor["strays"]) == (False, None)
    finally:
        app.state.store_live.discard(live)
    disk = (await client.get("/api/admin/disk", headers=as_admin())).json()["app"]
    assert (disk["janitor_brake"], disk["strays"]) == (False, None)


async def test_every_file_a_stray_is_refused(swept: FastAPI, client: httpx.AsyncClient) -> None:
    """A lost or replaced database: the page says to restore it instead."""
    app = swept
    data_dir = app.state.settings.data_dir
    # An empty table.
    lone = plant_blob(data_dir, 30 * DAY, b"lone")
    await post(client, "janitor")
    assert app.state.store_janitor["brake"] is True
    response = await post(client, "strays/delete", {"files": 1, "bytes": 4})
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "all_strays"
    assert filestore.blob_path(data_dir, lone).exists()
    # Rows, but none naming a file there: every file is still a stray.
    more = [plant_blob(data_dir, 30 * DAY, b"lone") for _ in range(24)]
    await add_blob_rows(data_dir, [filestore.new_id() for _ in range(3)])
    await post(client, "janitor")
    assert app.state.store_janitor["strays"] == {"files": 25, "bytes": 100, "all_files": 25}
    response = await post(client, "strays/delete", {"files": 25, "bytes": 100})
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "all_strays"
    assert all(filestore.blob_path(data_dir, blob).exists() for blob in [lone, *more])
    # The check comes before the figures are compared.
    response = await post(client, "strays/delete", {"files": 5, "bytes": 5})
    assert response.json()["detail"]["error"] == "all_strays"


async def test_an_empty_table_is_refused_though_the_counts_differ(
    swept: FastAPI, client: httpx.AsyncClient
) -> None:
    """With no row at all, a file inside the grace period or in flight
    keeps the strays short of every file: the empty table alone refuses."""
    app = swept
    data_dir = app.state.settings.data_dir
    strays = [plant_blob(data_dir, 30 * DAY) for _ in range(21)]
    young = plant_blob(data_dir, filestore.BLOB_GRACE_S / 2)
    in_flight = plant_blob(data_dir, 30 * DAY)
    app.state.store_live.add(in_flight)
    try:
        assert (await post(client, "janitor")).json()["paused"] is True
        assert app.state.store_janitor["strays"] == {"files": 21, "bytes": 84, "all_files": 23}
        response = await post(client, "strays/delete", {"files": 21, "bytes": 84})
    finally:
        app.state.store_live.discard(in_flight)
    assert (response.status_code, response.json()["detail"]["error"]) == (409, "all_strays")
    assert all(
        filestore.blob_path(data_dir, blob).exists() for blob in [*strays, young, in_flight]
    )


async def test_the_review_is_busy_while_the_lock_is_held_whatever_the_pause(
    swept: FastAPI, client: httpx.AsyncClient
) -> None:
    await stage_pause(swept)
    lock = swept.state.janitor_lock
    await lock.acquire()
    try:
        response = await post(client, "strays/delete", {"files": 21, "bytes": 84})
        assert (response.status_code, response.json()) == (409, {"detail": BUSY})
    finally:
        lock.release()
    assert swept.state.store_janitor["brake"] is True
