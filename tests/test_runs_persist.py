"""M5.7: a wizard or probe run outlives the page that started it. The
probe's result persists (migration 009, ``context_probes``); the wizard's
progress route and a new probe GET return the STORED result once nothing is
in flight; the endpoint detail carries per-row ``runs`` (in flight or stored,
with ``started_at`` / ``ran_at``) so a page that comes back restores its
rows in one round trip; and the in-flight slot is released AFTER the store,
so a poll that sees ``running`` turn false never reads the previous run's
report as this one's."""

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import as_admin, as_user, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI

from bungalow import contextprobe
from bungalow.contextprobe import PROBE_START_TOKENS, PROGRESS_KEY_SUFFIX
from bungalow.db import MIGRATIONS_DIR, connect, db_path, run_migrations
from bungalow.routes import admin as admin_module

JSON = {"Content-Type": "application/json"}
EP = "/api/admin/endpoints/ep-1"
PROBE = f"{EP}/models/test-model/measure-context"
WIZARD = f"{EP}/models/test-model/wizard"


async def rows(app: FastAPI, table: str) -> list[dict[str, Any]]:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute(f"SELECT * FROM {table} ORDER BY rowid")
        return [dict(row) for row in await cursor.fetchall()]
    finally:
        await db.close()


async def landed(client: httpx.AsyncClient, url: str = PROBE) -> dict[str, Any]:
    """Poll the GET until the run the POST started has stored its result."""
    for _ in range(400):
        state = (await client.get(url, headers=as_admin())).json()
        if not state["running"]:
            assert state["result"] is not None, "the run ended without storing a result"
            return state["result"]
        await asyncio.sleep(0.01)
    raise AssertionError("the probe never landed")


async def detail_runs(client: httpx.AsyncClient, model: str = "test-model") -> dict[str, Any]:
    response = await client.get(EP, headers=as_admin())
    assert response.status_code == 200, response.text
    return next(row for row in response.json()["models"] if row["model"] == model)["runs"]


# --- migration 009 --------------------------------------------------------------


async def test_migration_009_adds_context_probes_with_cascade(tmp_path: Path) -> None:
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("00[1-8]_*.sql")):
        shutil.copy(file, older / file.name)
    db_file = tmp_path / "b.db"
    await run_migrations(db_file, older)
    db = await connect(db_file)
    try:
        await db.execute(
            "INSERT INTO endpoints (id, name, base_url, created_at)"
            " VALUES ('e', 'E', 'http://x', 't')"
        )
        await db.commit()
        assert int((await (await db.execute("PRAGMA user_version")).fetchone())[0]) == 8
    finally:
        await db.close()
    await run_migrations(db_file, MIGRATIONS_DIR)
    db = await connect(db_file)
    try:
        assert int((await (await db.execute("PRAGMA user_version")).fetchone())[0]) == 12
        await db.execute(
            "INSERT INTO context_probes (endpoint_id, model, ran_at, result)"
            " VALUES ('e', 'm', 't1', '{}')"
        )
        # One row per (endpoint, model): the second insert must conflict, not duplicate.
        with pytest.raises(Exception, match="UNIQUE"):
            await db.execute(
                "INSERT INTO context_probes (endpoint_id, model, ran_at, result)"
                " VALUES ('e', 'm', 't2', '{}')"
            )
        await db.execute("DELETE FROM endpoints WHERE id = 'e'")
        await db.commit()
        cursor = await db.execute("SELECT count(*) FROM context_probes")
        assert (await cursor.fetchone())[0] == 0  # cascaded away with the endpoint
    finally:
        await db.close()


# --- the probe persists and is readable --------------------------------------


async def test_probe_result_persists_and_a_rerun_replaces_it(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    # Nothing probed yet: the GET says so, in the shape the page restores from.
    response = await client.get(PROBE, headers=as_admin())
    assert response.status_code == 200
    assert response.json() == {
        "running": False,
        "started_at": None,
        "progress": None,
        "result": None,
    }
    assert (await detail_runs(client))["probe"] == {
        "running": False,
        "started_at": None,
        "ran_at": None,
    }

    assert (await client.post(PROBE, headers=as_admin() | JSON)).status_code == 202
    first = await landed(client)
    # The same form as the wizard's ran_at.
    assert isinstance(first["ran_at"], str) and first["ran_at"].endswith("+00:00")
    assert first["proposed_context_length"] == PROBE_START_TOKENS
    stored = await rows(app, "context_probes")
    assert [(r["endpoint_id"], r["model"], r["ran_at"]) for r in stored] == [
        ("ep-1", "test-model", first["ran_at"])
    ]
    assert json.loads(stored[0]["result"]) == first
    # The GET returns exactly what was stored; the detail carries its ran_at.
    assert (await client.get(PROBE, headers=as_admin())).json() == {
        "running": False,
        "started_at": None,
        "progress": None,
        "result": first,
    }
    assert (await detail_runs(client))["probe"]["ran_at"] == first["ran_at"]
    # model_settings untouched: the number is still the admin's to apply.
    assert (await rows(app, "model_settings"))[0]["context_length"] == 8192

    fake_openai.max_context_tokens = 40000
    assert (await client.post(PROBE, headers=as_admin() | JSON)).status_code == 202
    second = await landed(client)
    assert second["proposed_context_length"] == 36864
    assert second["ran_at"] >= first["ran_at"]
    stored = await rows(app, "context_probes")
    assert len(stored) == 1 and json.loads(stored[0]["result"]) == second
    assert (await client.get(PROBE, headers=as_admin())).json()["result"] == second


async def test_probe_get_reports_a_run_in_flight_and_releases_after_the_store(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app)
    # A previous result to hold still: a poll during THIS run must never read it.
    assert (await client.post(PROBE, headers=as_admin() | JSON)).status_code == 202
    previous = await landed(client)
    reached = asyncio.Event()
    release = asyncio.Event()
    stored = asyncio.Event()
    release_store = asyncio.Event()
    real_stream = contextprobe.probe_stream
    real_store = admin_module.store_context_probe

    async def gated_stream(*args: Any, **kwargs: Any) -> dict[str, Any]:
        reached.set()
        await release.wait()
        return await real_stream(*args, **kwargs)

    async def gated_store(*args: Any, **kwargs: Any) -> None:
        stored.set()
        await release_store.wait()
        await real_store(*args, **kwargs)

    monkeypatch.setattr(contextprobe, "probe_stream", gated_stream)
    monkeypatch.setattr(admin_module, "store_context_probe", gated_store)
    fake_openai.max_context_tokens = 40000
    assert (await client.post(PROBE, headers=as_admin() | JSON)).status_code == 202
    try:
        await asyncio.wait_for(reached.wait(), 5)
        state = (await client.get(PROBE, headers=as_admin())).json()
        assert state["running"] is True and state["result"] is None
        assert isinstance(state["started_at"], str)
        since = state["progress"]["current"]["since"]
        assert state["progress"] == {
            "steps": [],
            "current": {"tokens": PROBE_START_TOKENS, "since": since},
        }
        runs = await detail_runs(client)
        assert runs["probe"]["running"] is True
        assert runs["probe"]["started_at"] == state["started_at"]
        assert runs["probe"]["ran_at"] == previous["ran_at"]  # the stored one, until replaced
        release.set()
        # The probe has finished but the store is gated: still "running" to a
        # poll, so nobody reads the PREVIOUS result as this run's.
        await asyncio.wait_for(stored.wait(), 5)
        state = (await client.get(PROBE, headers=as_admin())).json()
        assert state["running"] is True and state["result"] is None
    finally:
        release.set()
        release_store.set()
    result = await landed(client)
    assert result["proposed_context_length"] == 36864
    state = (await client.get(PROBE, headers=as_admin())).json()
    assert state["running"] is False and state["result"] == result
    assert ("ep-1", "test-model", PROGRESS_KEY_SUFFIX) not in app.state.wizard_progress
    assert app.state.run_started_at == {}


async def test_probe_get_gates_like_the_post(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    unknown = "/api/admin/endpoints/nope/models/x/measure-context"
    assert (await client.get(unknown, headers=as_admin())).status_code == 404

    assert (await client.get(PROBE, headers=as_user("u-1"))).status_code == 403
    assert (await client.get(PROBE)).status_code == 401


# --- the wizard: stored report on the progress route, detail runs ---------


async def test_wizard_progress_carries_the_stored_report_and_the_detail_its_ran_at(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    assert (await detail_runs(client))["wizard"] == {
        "running": False,
        "started_at": None,
        "ran_at": None,
    }
    landed = (await client.post(WIZARD, headers=as_admin() | JSON)).json()
    progress = (await client.get(WIZARD, headers=as_admin())).json()
    assert progress["running"] is False and progress["run"] == landed
    assert (await detail_runs(client))["wizard"]["ran_at"] == landed["ran_at"]


async def test_wizard_progress_ignores_the_m35_placeholder_row(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """A row migration 006 wrote has ``ran_at`` NULL and a report that is
    only ``migrated_from``: not a run anyone can restore."""
    await seed_model(app)
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(
            "INSERT INTO wizard_runs (endpoint_id, model, ran_at, report, proposed, unmeasured)"
            " VALUES ('ep-1', 'test-model', NULL, '{\"migrated_from\": {}}', NULL, '[]')"
        )
        await db.commit()
    finally:
        await db.close()
    progress = (await client.get(WIZARD, headers=as_admin())).json()
    assert progress == {"running": False, "started_at": None, "steps": [], "run": None}
    assert (await detail_runs(client))["wizard"]["ran_at"] is None


async def test_wizard_releases_the_slot_after_the_store(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app)
    previous = (await client.post(WIZARD, headers=as_admin() | JSON)).json()
    stored = asyncio.Event()
    release_store = asyncio.Event()
    real_store = admin_module.store_wizard_run

    async def gated_store(*args: Any, **kwargs: Any) -> None:
        stored.set()
        await release_store.wait()
        await real_store(*args, **kwargs)

    monkeypatch.setattr(admin_module, "store_wizard_run", gated_store)
    run = asyncio.create_task(client.post(WIZARD, headers=as_admin() | JSON))
    try:
        await asyncio.wait_for(stored.wait(), 5)
        progress = (await client.get(WIZARD, headers=as_admin())).json()
        assert progress["running"] is True and progress["run"] is None
        runs = await detail_runs(client)
        assert runs["wizard"]["running"] is True and runs["wizard"]["ran_at"] == previous["ran_at"]
    finally:
        release_store.set()
    landed = (await run).json()
    assert landed["ran_at"] >= previous["ran_at"]
    progress = (await client.get(WIZARD, headers=as_admin())).json()
    assert progress["running"] is False and progress["run"] == landed
    assert app.state.wizard_progress == {} and app.state.run_started_at == {}
