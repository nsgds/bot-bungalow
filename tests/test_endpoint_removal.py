"""M16 A1: removing an endpoint that chats still use.

The delete tries the hard delete first and falls to the soft path on the
foreign key: the row stays with ``removed_at``, no address and no key, its
model rows, wizard runs and probes deleted. Its chats stay readable and
refuse everything that would reach a model (``endpoint_removed``), with no
upstream request. The row goes once no chat uses it — by the chat delete,
the project delete and the startup sweep, none of which may take a live
endpoint. A turn already past its check when the delete commits is stopped
as a Stop would. Every SQL statement naming ``endpoints`` filters on
``removed_at`` or is on a short allowlist."""

import ast
import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import app_with, as_admin, as_user, down_script, seed_model
from fastapi import FastAPI
from test_files_upload import execute, new_project, query
from test_streaming_routes import GatedFake, send, sse_events, start_conversation, wait_for
from test_tool_loop import answer, bodies, call, project_chat, step

from bungalow import availability, tools, turnrun, upstream
from bungalow.db import MIGRATIONS_DIR, connect, db_path, run_migrations
from bungalow.routes import admin as admin_module
from bungalow.routes import conversations as conversations_module
from bungalow.streamhub import hub

JSON = {"Content-Type": "application/json"}
BUNGALOW = Path(__file__).resolve().parent.parent / "bungalow"
DOWN_026 = MIGRATIONS_DIR / "down" / "026_admin.sql"


@pytest.fixture
def fake_openai() -> GatedFake:
    return GatedFake(models=["test-model"])


async def remove(client: httpx.AsyncClient, endpoint_id: str = "ep-1") -> httpx.Response:
    return await client.delete(f"/api/admin/endpoints/{endpoint_id}", headers=as_admin() | JSON)


async def endpoint_row(app: FastAPI, endpoint_id: str = "ep-1") -> tuple[Any, ...] | None:
    rows = await query(
        app, "SELECT name, base_url, api_key, removed_at FROM endpoints WHERE id = ?", endpoint_id
    )
    return rows[0] if rows else None


async def counts_for(app: FastAPI, endpoint_id: str = "ep-1") -> dict[str, int]:
    return {
        table: (
            await query(app, f"SELECT COUNT(*) FROM {table} WHERE endpoint_id = ?", endpoint_id)
        )[0][0]
        for table in ("model_settings", "wizard_runs", "context_probes")
    }


async def seed_measurements(app: FastAPI, endpoint_id: str = "ep-1") -> None:
    await execute(
        app,
        "INSERT INTO wizard_runs (endpoint_id, model, ran_at, report)"
        " VALUES (?, 'test-model', 't', '{}')",
        endpoint_id,
    )
    await execute(
        app,
        "INSERT INTO context_probes (endpoint_id, model, ran_at, result)"
        " VALUES (?, 'test-model', 't', '{}')",
        endpoint_id,
    )


def upstream_calls(fake: GatedFake) -> int:
    return len(fake.requests)


# --- the soft delete -----------------------------------------------------------


async def test_an_endpoint_in_use_keeps_only_its_name(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app, api_key="sk-secret-key", base_url="http://user:pw@fake")
    await seed_measurements(app)
    chat = await start_conversation(client)

    response = await remove(client)

    assert response.status_code == 204
    name, base_url, api_key, removed_at = await endpoint_row(app)
    assert (name, base_url, api_key) == ("Test endpoint", "", None)
    assert removed_at is not None
    assert await counts_for(app) == {"model_settings": 0, "wizard_runs": 0, "context_probes": 0}
    assert (
        await client.get(f"/api/conversations/{chat}", headers=as_user("alice"))
    ).status_code == 200


async def test_an_unused_endpoint_is_deleted_outright(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    await seed_measurements(app)
    assert (await remove(client)).status_code == 204
    assert await endpoint_row(app) is None
    assert await counts_for(app) == {"model_settings": 0, "wizard_runs": 0, "context_probes": 0}


async def test_a_chat_created_after_the_lookup_turns_the_delete_soft(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No count decides hard or soft: a chat landing between the route's
    lookup and its delete makes the hard delete fail on the foreign key,
    and the route removes instead (never a 409 or a 500)."""
    await seed_model(app)
    await start_conversation(client)
    await execute(app, "DELETE FROM conversations")
    real = admin_module._endpoint_row

    async def then_a_chat(db: Any, endpoint_id: str) -> Any:
        row = await real(db, endpoint_id)
        await execute(
            app,
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
            " updated_at) VALUES ('late', 'alice', ?, 'test-model', 'T', 't', 't')",
            endpoint_id,
        )
        return row

    monkeypatch.setattr(admin_module, "_endpoint_row", then_a_chat)
    assert (await remove(client)).status_code == 204
    row = await endpoint_row(app)
    assert row is not None and row[3] is not None


async def test_the_list_counts_chats_without_asking_upstream(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    await start_conversation(client)
    await start_conversation(client)
    before = upstream_calls(fake_openai)
    listed = await client.get("/api/admin/endpoints", headers=as_admin())
    assert [(e["id"], e["chats"]) for e in listed.json()] == [("ep-1", 2)]
    assert upstream_calls(fake_openai) == before


async def test_a_removed_endpoint_is_gone_for_the_admin(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    await start_conversation(client)
    await remove(client)
    base = "/api/admin/endpoints/ep-1"
    model = f"{base}/models/test-model"
    attempts = [
        await client.get(base, headers=as_admin()),
        await client.put(base, json={"name": "x", "base_url": "http://x"}, headers=as_admin()),
        await remove(client),
        await client.put(model, json={"context_length": 8192, "enabled": True}, headers=as_admin()),
        await client.delete(model, headers=as_admin() | JSON),
        await client.post(f"{model}/wizard", headers=as_admin() | JSON),
        await client.post(f"{model}/measure-context", headers=as_admin() | JSON),
    ]
    assert [a.status_code for a in attempts] == [404] * len(attempts)
    listed = await client.get("/api/admin/endpoints", headers=as_admin())
    assert [e["id"] for e in listed.json()] == []
    assert await counts_for(app) == {"model_settings": 0, "wizard_runs": 0, "context_probes": 0}
    assert (await endpoint_row(app))[1] == ""


async def test_the_upsert_never_writes_a_model_row_onto_a_removed_endpoint(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route's own lookup can pass just before a removal commits; the
    insert itself requires a live endpoint."""
    await seed_model(app)
    await start_conversation(client)
    stale = (await query(app, "SELECT * FROM endpoints WHERE id = 'ep-1'"))[0]
    await remove(client)

    async def stale_lookup(db: Any, endpoint_id: str) -> Any:
        return stale

    monkeypatch.setattr(admin_module, "_endpoint_row", stale_lookup)
    response = await client.put(
        "/api/admin/endpoints/ep-1/models/test-model",
        json={"context_length": 8192, "enabled": True},
        headers=as_admin(),
    )
    assert response.status_code == 404
    assert await counts_for(app) == {"model_settings": 0, "wizard_runs": 0, "context_probes": 0}


# --- what its chats can still do -------------------------------------------------


async def test_its_chats_read_endpoint_removed_without_asking_upstream(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    await remove(client)
    before = upstream_calls(fake_openai)

    checked = await client.get(f"/api/conversations/{chat}/availability", headers=as_user("alice"))
    sent = await send(client, chat, "still there?")
    compacted = await client.post(
        f"/api/conversations/{chat}/compact", json={}, headers=as_user("alice")
    )
    created = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model"},
        headers=as_user("alice"),
    )
    models = await client.get("/api/models", headers=as_user("alice"))

    assert checked.json() == {"available": False, "reason": "endpoint_removed"}
    assert sent.status_code == 409
    assert sent.json()["detail"] == {"error": "model_unavailable", "reason": "endpoint_removed"}
    assert compacted.json()["detail"] == {
        "error": "model_unavailable",
        "reason": "endpoint_removed",
    }
    assert created.status_code == 422
    assert models.json() == []
    assert upstream_calls(fake_openai) == before


async def test_check_availability_reads_the_removal_first() -> None:
    """Before any probe and before the settings row: a removed endpoint
    with a settings row (planted) still reads removed."""

    class Db:
        def __init__(self) -> None:
            self.sql: list[str] = []

        async def execute(self, sql: str, params: Any) -> Any:
            self.sql.append(sql)

            class Cursor:
                async def fetchone(self) -> Any:
                    return {"id": "e", "removed_at": "t", "base_url": ""}

            return Cursor()

    db = Db()
    found = await availability.check_availability(
        None,
        db,
        {"endpoint_id": "e", "model": "m"},  # type: ignore[arg-type]
    )
    assert (found.available, found.reason) == (False, "endpoint_removed")
    assert len(db.sql) == 1 and "FROM endpoints" in db.sql[0]


async def test_an_empty_address_fails_before_any_connection() -> None:
    """httpx's real transport refuses ``/v1/...`` before opening a socket;
    the client maps it to unreachable. (A MockTransport would accept the
    relative URL, so this test uses the real one.)"""
    endpoint = {"base_url": "", "api_key": None, "output_cap_param": "max_tokens"}
    async with httpx.AsyncClient() as client:
        with pytest.raises(upstream.UpstreamUnreachable, match="protocol"):
            await upstream.list_models(endpoint, client=client)
        with pytest.raises(upstream.UpstreamUnreachable, match="protocol"):
            async for _ in upstream.chat_completion_stream(
                {**endpoint, "send_include_usage": 1},
                {
                    "model": "m",
                    "max_output_tokens": 16,
                    "context_length": 1024,
                    "reasoning_shape": "none",
                    "reasoning_levels": '["on"]',
                    "reasoning_default": "on",
                    "reasoning_fragments": '{"on": {}}',
                    "resend_reasoning": 0,
                },
                [{"role": "user", "content": "x"}],
                client=client,
            ):
                pass


async def test_the_chat_list_tool_says_its_model_is_unavailable(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, _ = await project_chat(app, client)
    rows = await query(app, tools._LIST_CHATS_SQL.replace("?", "'%s'") % (project_id, "alice"))
    assert rows and all(row[7] is not None for row in rows)
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("UPDATE endpoints SET removed_at = 't', base_url = '' WHERE id = 'ep-1'")
        await db.execute("DELETE FROM model_settings WHERE endpoint_id = 'ep-1'")
        await db.commit()
        cursor = await db.execute(tools._LIST_CHATS_SQL, (project_id, "alice"))
        listed = [dict(row) for row in await cursor.fetchall()]
    finally:
        await db.close()
    assert listed and all(row["send_include_usage"] is None for row in listed)
    assert all(
        "its model isn't available right now" in tools._chat_line(row, False) for row in listed
    )


# --- turns already running ------------------------------------------------------


async def test_a_reply_streaming_at_the_delete_ends_as_a_stop(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    fake_openai.gate_after = 2
    fake_openai.script_stream(["Hel", "lo"])
    task = asyncio.create_task(send(client, chat, "doomed", stream=True))
    try:
        await wait_for(lambda: _buffered(chat))
        assert (await remove(client)).status_code == 204
    finally:
        fake_openai.gate.set()
    events = sse_events((await task).text)
    assert events[-1]["type"] == "cancelled"
    assert events[-1]["draft"] == "doomed"
    detail = await client.get(f"/api/conversations/{chat}", headers=as_user("alice"))
    assert detail.json()["generating"] is False
    assert detail.json()["draft"] == "doomed"
    assert detail.json()["messages"] == []


async def _buffered(chat: str) -> bool:
    generation = hub.get(chat)
    return generation is not None and len(generation.events) >= 1


async def test_a_turn_between_tool_steps_at_the_delete_ends_as_a_stop(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The delete commits while a tool step runs (inside the turn's own
    task): the next step never starts, and the turn goes back to its draft."""
    _, chat = await project_chat(app, client)
    real = tools.run_call
    removals: list[asyncio.Task[httpx.Response]] = []

    async def then_remove(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        result = await real(ctx, step_call, **kwargs)
        removal = asyncio.create_task(remove(client))
        removals.append(removal)
        await asyncio.shield(removal)
        return result

    monkeypatch.setattr(tools, "run_call", then_remove)
    step(fake_openai, call("list_files", {}, call_id="r1"))
    answer(fake_openai, "never sent")
    response = await send(client, chat, "while it lasts")
    assert (await removals[0]).status_code == 204
    assert response.status_code == 200, response.text
    assert response.json()["cancelled"] is True
    assert response.json()["draft"] == "while it lasts"
    assert len(bodies(fake_openai)) == 1
    detail = await client.get(f"/api/conversations/{chat}", headers=as_user("alice"))
    assert detail.json()["generating"] is False
    assert detail.json()["messages"] == []


async def test_a_delete_between_the_preflight_and_the_check_reaches_no_model(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The order the window rests on: the send's pre-flight is registered
    before its availability check, so a delete committing in between either
    stops that pre-flight or is seen by the check. No upstream request."""
    await seed_model(app)
    chat = await start_conversation(client)
    real = turnrun.check_availability
    seen: list[bool] = []

    async def remove_first(app_: Any, db: Any, conversation: Any) -> Any:
        seen.append(hub.user_preflight(chat))
        await asyncio.shield(asyncio.create_task(remove(client)))
        return await real(app_, db, conversation)

    monkeypatch.setattr(turnrun, "check_availability", remove_first)
    before = upstream_calls(fake_openai)
    response = await send(client, chat, "racing")
    assert seen == [True]
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["reason"] == "endpoint_removed"
    assert upstream_calls(fake_openai) == before


async def test_a_delete_just_after_a_passed_check_stops_the_preflight(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The window itself: the check passed on the old row, then the removal
    commits. The send's registered pre-flight is stopped, so it answers
    cancelled and never makes its request."""
    await seed_model(app)
    chat = await start_conversation(client)
    real = turnrun.check_availability

    async def then_remove(app_: Any, db: Any, conversation: Any) -> Any:
        found = await real(app_, db, conversation)
        assert found.available is not False
        await asyncio.shield(asyncio.create_task(remove(client)))
        return found

    monkeypatch.setattr(turnrun, "check_availability", then_remove)
    completions = len(fake_openai.completion_bodies())
    response = await send(client, chat, "racing")
    assert response.status_code == 200, response.text
    assert response.json()["cancelled"] is True
    assert response.json()["draft"] == "racing"
    assert len(fake_openai.completion_bodies()) == completions


async def test_a_delete_between_a_compacts_preflight_and_its_check_reaches_no_model(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app)
    chat = await start_conversation(client)
    for turn in range(3):
        assert (await send(client, chat, f"turn {turn}")).status_code == 201
    real = conversations_module.check_availability
    seen: list[bool] = []

    async def remove_first(app_: Any, db: Any, conversation: Any) -> Any:
        seen.append(hub.user_preflight(chat))
        await asyncio.shield(asyncio.create_task(remove(client)))
        return await real(app_, db, conversation)

    monkeypatch.setattr(conversations_module, "check_availability", remove_first)
    before = upstream_calls(fake_openai)
    response = await client.post(
        f"/api/conversations/{chat}/compact", json={}, headers=as_user("alice")
    )
    assert seen == [True], response.text
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["reason"] == "endpoint_removed"
    assert upstream_calls(fake_openai) == before


async def test_a_wizard_run_in_flight_is_stopped_and_stores_nothing(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    await start_conversation(client)
    fake_openai.delay_s = 30
    run = asyncio.create_task(
        client.post("/api/admin/endpoints/ep-1/models/test-model/wizard", headers=as_admin() | JSON)
    )
    await wait_for(_wizard_running(app))
    assert (await remove(client)).status_code == 204
    response = await asyncio.wait_for(run, 5)
    assert response.status_code == 409
    assert response.json()["detail"] == {"error": "endpoint_removed"}
    assert await counts_for(app) == {"model_settings": 0, "wizard_runs": 0, "context_probes": 0}
    assert app.state.wizard_tasks == {}


async def test_a_context_probe_in_flight_stores_nothing(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    await start_conversation(client)
    fake_openai.delay_s = 0.3
    url = "/api/admin/endpoints/ep-1/models/test-model/measure-context"
    assert (await client.post(url, headers=as_admin() | JSON)).status_code == 202
    assert app.state.probe_runs
    assert (await remove(client)).status_code == 204

    async def ended() -> bool:
        return not app.state.probe_runs

    await wait_for(ended)
    assert await counts_for(app) == {"model_settings": 0, "wizard_runs": 0, "context_probes": 0}


def _wizard_running(app: FastAPI) -> Any:
    async def running() -> bool:
        return bool(app.state.wizard_tasks)

    return running


# --- going for good -------------------------------------------------------------


async def test_deleting_the_last_chat_deletes_the_removed_endpoint(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    first = await start_conversation(client)
    second = await start_conversation(client)
    await remove(client)
    await client.delete(f"/api/conversations/{first}", headers=as_user("alice") | JSON)
    assert await endpoint_row(app) is not None
    await client.delete(f"/api/conversations/{second}", headers=as_user("alice") | JSON)
    assert await endpoint_row(app) is None


async def test_deleting_the_project_deletes_the_removed_endpoint(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, _ = await project_chat(app, client)
    await remove(client)
    assert await endpoint_row(app) is not None
    response = await client.delete(f"/api/projects/{project_id}", headers=as_user("alice") | JSON)
    assert response.status_code == 204, response.text
    assert await endpoint_row(app) is None


async def test_a_live_unused_endpoint_survives_every_sweep(
    tmp_path: Path, fake_openai: GatedFake
) -> None:
    """Control: the chat delete, the project delete and the startup sweep
    never take a live endpoint, with its model rows."""
    async with app_with(tmp_path, fake_openai) as (app, client):
        await seed_model(app)
        await seed_model(app, endpoint_id="ep-live", model="other-model")
        chat = await start_conversation(client)
        await client.delete(f"/api/conversations/{chat}", headers=as_user("alice") | JSON)
        project_id = await new_project(client)
        response = await client.delete(
            f"/api/projects/{project_id}", headers=as_user("alice") | JSON
        )
        assert response.status_code == 204
        assert await endpoint_row(app, "ep-live") is not None
        assert await endpoint_row(app, "ep-1") is not None
    async with app_with(tmp_path, fake_openai) as (app, _):
        assert await endpoint_row(app, "ep-live") is not None
        assert await endpoint_row(app, "ep-1") is not None
        assert (await counts_for(app, "ep-live"))["model_settings"] == 1


async def test_the_startup_sweep_deletes_a_removed_endpoint_left_unused(
    tmp_path: Path, fake_openai: GatedFake
) -> None:
    async with app_with(tmp_path, fake_openai) as (app, client):
        await seed_model(app)
        await start_conversation(client)
        await seed_model(app, endpoint_id="ep-kept", model="kept-model")
        await execute(
            app,
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
            " updated_at) VALUES ('k', 'alice', 'ep-kept', 'kept-model', 'T', 't', 't')",
        )
        await remove(client)
        await remove(client, "ep-kept")
        await execute(app, "DELETE FROM conversations WHERE endpoint_id = 'ep-1'")
        assert await endpoint_row(app) is not None
    async with app_with(tmp_path, fake_openai) as (app, _):
        assert await endpoint_row(app) is None
        assert (await endpoint_row(app, "ep-kept"))[3] is not None


def test_the_sweep_statement_alone_keeps_live_and_used_rows(tmp_path: Path) -> None:
    """The statement, not the foreign key, protects a used removed row:
    the same with foreign keys off."""
    from bungalow.deletion import SWEEP_REMOVED_ENDPOINTS_SQL

    db_file = tmp_path / "b.db"
    asyncio.run(run_migrations(db_file))
    for foreign_keys in ("ON", "OFF"):
        conn = sqlite3.connect(db_file)
        conn.execute(f"PRAGMA foreign_keys={foreign_keys}")
        conn.execute("DELETE FROM conversations")
        conn.execute("DELETE FROM endpoints")
        conn.execute(
            "INSERT OR IGNORE INTO users (uid, username, is_seen_admin, last_seen)"
            " VALUES ('u','u',0,'t')"
        )
        conn.executemany(
            "INSERT INTO endpoints (id, name, base_url, created_at, removed_at)"
            " VALUES (?, ?, ?, 't', ?)",
            [("live", "L", "http://x", None), ("used", "U", "", "t"), ("gone", "G", "", "t")],
        )
        conn.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
            " updated_at) VALUES ('c', 'u', 'used', 'm', 'T', 't', 't')"
        )
        conn.execute(SWEEP_REMOVED_ENDPOINTS_SQL)
        assert sorted(r[0] for r in conn.execute("SELECT id FROM endpoints")) == ["live", "used"]
        conn.rollback()
        conn.close()


# --- one gate for "live" ----------------------------------------------------------

# Allowed per function, not per statement: a new statement inside one of these
# functions passes unseen, so a change to them needs its own review.

ALLOWED = {
    ("availability.py", "check_availability"),
    ("deletion.py", "<module>"),
    ("routes/admin.py", "create_endpoint"),
    ("routes/admin.py", "delete_endpoint"),
}
VERBS = (
    "FROM endpoints",
    "JOIN endpoints",
    "UPDATE endpoints",
    "INSERT INTO endpoints",
    "DELETE FROM endpoints",
)


def _sql_strings(source: str) -> list[tuple[str, str]]:
    """Every string constant (adjacent literals are one constant to ast)
    with the function it sits in."""
    tree = ast.parse(source)
    found: list[tuple[str, str]] = []

    def walk(node: ast.AST, where: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = (
                child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else where
            )
            if isinstance(child, ast.Constant) and isinstance(child.value, str):
                found.append((where, " ".join(child.value.split())))
            elif isinstance(child, ast.JoinedStr):
                text = "".join(
                    v.value if isinstance(v, ast.Constant) else "{}" for v in child.values
                )
                found.append((where, " ".join(text.split())))
            walk(child, name)

    walk(tree, "<module>")
    return found


def unfiltered(root: Path) -> list[str]:
    bad = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        for where, text in _sql_strings(path.read_text()):
            if not any(verb in text for verb in VERBS):
                continue
            if "removed_at" in text or (rel, where) in ALLOWED:
                continue
            bad.append(f"{rel}:{where}: {text[:80]}")
    return bad


def test_every_statement_on_endpoints_filters_removed_or_is_allowed() -> None:
    assert unfiltered(BUNGALOW) == []


def test_the_scan_catches_split_literals_and_writes(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "async def reader(db):\n"
        "    await db.execute(\n"
        '        "SELECT name"\n'
        '        " FROM endpoints WHERE id = ?", (1,)\n'
        "    )\n"
        "async def writer(db):\n"
        '    await db.execute("UPDATE endpoints SET name = ?", ("x",))\n'
        "async def fine(db):\n"
        '    await db.execute("SELECT 1 FROM endpoints WHERE removed_at IS NULL")\n'
    )
    found = unfiltered(tmp_path)
    assert [line.split(":")[1] for line in found] == ["reader", "writer"]


# --- schema 26 and the way back -------------------------------------------------------


def _schema(db_file: Path) -> dict[str, str]:
    conn = sqlite3.connect(db_file)
    try:
        return {
            name: sql
            for name, sql in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name"
            )
        }
    finally:
        conn.close()


def _migrate_to(db_file: Path, tmp_path: Path, last: int) -> None:
    import shutil

    folder = tmp_path / f"upto{last}"
    folder.mkdir(exist_ok=True)
    for file in sorted(MIGRATIONS_DIR.glob("[0-9]*.sql")):
        if int(file.name[:3]) <= last:
            shutil.copy(file, folder / file.name)
    asyncio.run(run_migrations(db_file, folder))


def test_026_adds_two_columns_and_changes_no_row(tmp_path: Path) -> None:
    db_file = tmp_path / "b.db"
    _migrate_to(db_file, tmp_path, 25)
    conn = sqlite3.connect(db_file)
    conn.execute(
        "INSERT INTO endpoints (id, name, base_url, created_at) VALUES ('e', 'E', 'http://x', 't')"
    )
    conn.execute(
        "INSERT INTO model_settings (id, endpoint_id, model, enabled, context_length,"
        " max_output_tokens) VALUES ('s', 'e', 'm', 1, 32768, 8192)"
    )
    conn.commit()
    before = conn.execute("SELECT * FROM model_settings").fetchall()
    conn.close()
    _migrate_to(db_file, tmp_path, 26)
    conn = sqlite3.connect(db_file)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 26
        rows = conn.execute("SELECT * FROM model_settings").fetchall()
        assert [row[:-1] for row in rows] == before and [row[-1] for row in rows] == [0]
        assert conn.execute("SELECT removed_at FROM endpoints").fetchall() == [(None,)]
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_the_down_script_returns_schema_25_with_every_row(tmp_path: Path) -> None:
    fresh25 = tmp_path / "fresh25.db"
    _migrate_to(fresh25, tmp_path, 25)
    db_file = tmp_path / "b.db"
    _migrate_to(db_file, tmp_path, 26)
    conn = sqlite3.connect(db_file)
    conn.execute(
        "INSERT INTO users (uid, username, is_seen_admin, last_seen) VALUES ('u','u',0,'t')"
    )
    conn.executemany(
        "INSERT INTO endpoints (id, name, base_url, created_at, removed_at)"
        " VALUES (?, ?, ?, 't', ?)",
        [("live", "L", "http://x", None), ("used", "U", "", "t"), ("gone", "G", "", "t")],
    )
    conn.execute(
        "INSERT INTO model_settings (id, endpoint_id, model, enabled, context_length,"
        " max_output_tokens, max_output_is_default) VALUES ('s', 'live', 'm', 1, 32768, 8192, 1)"
    )
    conn.execute(
        "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
        " updated_at) VALUES ('c', 'u', 'used', 'm', 'T', 't', 't')"
    )
    conn.commit()
    conn.executescript(down_script(DOWN_026))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 25
        assert sorted(r[0] for r in conn.execute("SELECT id FROM endpoints")) == ["live", "used"]
        assert conn.execute("SELECT base_url FROM endpoints WHERE id = 'used'").fetchone() == ("",)
        assert conn.execute(
            "SELECT model, context_length, max_output_tokens FROM model_settings"
        ).fetchall() == [("m", 32768, 8192)]
        assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone() == (1,)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
    assert _schema(db_file) == _schema(fresh25)


def test_the_runner_never_applies_the_down_script() -> None:
    assert DOWN_026.exists()
    assert DOWN_026 not in set(MIGRATIONS_DIR.glob("[0-9]*.sql"))
