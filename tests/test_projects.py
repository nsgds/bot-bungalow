"""Project Mode, part one (M9.1): projects and their chats (numbered, kept out
of the Simple list, sending exactly their own prompt), deletion with a
concurrent wind-down, the creation gate, isolation, and migrations 014–015."""

import asyncio
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import app_with, as_user, seed_model, upload_attachment
from fastapi import FastAPI
from test_compaction import CompactFake
from test_streaming_routes import sse_events, wait_for, wait_upstream_completion_called

from bungalow.config import load_settings
from bungalow.db import connect, db_path
from bungalow.streamhub import hub

PROMPT = {"name": "Scribe", "body": "You keep the minutes."}
JSON = {"Content-Type": "application/json"}


@pytest.fixture
def fake_openai() -> CompactFake:
    return CompactFake(models=["test-model"])


async def new_project(client: httpx.AsyncClient, name: str = "Garden", uid: str = "alice") -> str:
    response = await client.post("/api/projects", json={"name": name}, headers=as_user(uid))
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def new_chat(
    client: httpx.AsyncClient,
    project_id: str | None,
    uid: str = "alice",
    system_prompt: dict[str, str] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"endpoint_id": "ep-1", "model": "test-model"}
    if project_id is not None:
        body["project_id"] = project_id
    if system_prompt is not None:
        body["system_prompt"] = system_prompt
    response = await client.post("/api/conversations", json=body, headers=as_user(uid))
    assert response.status_code == 201, response.text
    return response.json()


async def send(
    client: httpx.AsyncClient, conversation_id: str, content: str, uid: str = "alice"
) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": content},
        headers=as_user(uid),
    )


async def detail(
    client: httpx.AsyncClient, conversation_id: str, uid: str = "alice"
) -> dict[str, Any]:
    response = await client.get(f"/api/conversations/{conversation_id}", headers=as_user(uid))
    assert response.status_code == 200, response.text
    return response.json()


def system_of(body: dict[str, Any]) -> str | None:
    first = body["messages"][0]
    return first["content"] if first["role"] == "system" else None


# --- projects -----------------------------------------------------------------


async def test_project_crud_and_list_order(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    older = await new_project(client, "  Older  ")
    newer = await new_project(client, "Newer")
    response = await client.get("/api/projects", headers=as_user("alice"))
    assert [p["id"] for p in response.json()] == [newer, older]
    assert response.json()[1]["name"] == "Older"  # stripped
    assert response.json()[1]["chat_count"] == 0

    # A chat in the older project makes it the most recently active.
    await new_chat(client, older)
    response = await client.get("/api/projects", headers=as_user("alice"))
    assert [p["id"] for p in response.json()] == [older, newer]
    assert response.json()[0]["chat_count"] == 1

    response = await client.put(
        f"/api/projects/{newer}", json={"name": "Renamed"}, headers=as_user("alice")
    )
    assert response.status_code == 200 and response.json()["name"] == "Renamed"
    response = await client.get(f"/api/projects/{newer}", headers=as_user("alice"))
    out = response.json()
    assert out["name"] == "Renamed"
    assert set(out) == {
        "id",
        "name",
        "created_at",
        "updated_at",
        "last_active",
        "chat_count",
        "files_changed_unseen",
        "encrypted",
        "locked",
    }

    for bad in ("", "   ", "x" * 81):
        response = await client.post("/api/projects", json={"name": bad}, headers=as_user("alice"))
        assert response.status_code == 422


async def test_projects_are_isolated(app: FastAPI, client: httpx.AsyncClient) -> None:
    """Every project route is a 404 for another user, probed with ids that
    exist so only the ownership check can answer; the owner's own requests
    are the control."""
    await seed_model(app)
    project_id = await new_project(client)
    chat = await new_chat(client, project_id)
    assert (await send(client, chat["id"], "hi")).status_code == 201
    probes = [
        ("GET", f"/api/projects/{project_id}", None),
        ("PUT", f"/api/projects/{project_id}", {"name": "Mine now"}),
        ("GET", f"/api/projects/{project_id}/conversations", None),
        ("GET", f"/api/conversations/{chat['id']}", None),
        ("GET", f"/api/conversations/{chat['id']}/meta", None),
        ("DELETE", f"/api/projects/{project_id}", None),
    ]
    bob = as_user("bob")
    assert (await client.get("/api/projects", headers=bob)).json() == []
    for method, path, body in probes:
        response = await client.request(method, path, json=body, headers=bob | JSON)
        assert response.status_code == 404, (method, path, response.status_code)
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model", "project_id": project_id},
        headers=bob,
    )
    assert response.status_code == 404
    # Control: the same reads answer the owner, and nothing of Bob's landed.
    for method, path, _ in probes:
        if method == "GET":
            response = await client.get(path, headers=as_user("alice"))
            assert response.status_code == 200, (path, response.status_code)
    project = (await client.get(f"/api/projects/{project_id}", headers=as_user("alice"))).json()
    assert project["name"] == "Garden"
    assert project["chat_count"] == 1


async def test_projects_group_limits_creation_only(
    tmp_path: Path, fake_openai: CompactFake
) -> None:
    async with app_with(tmp_path, fake_openai, projects_group="planners") as (app, client):
        await seed_model(app)
        planner = as_user("alice", groups=["planners"])
        outsider = as_user("alice")  # the same user, after leaving the group
        me = (await client.get("/api/me", headers=outsider)).json()
        assert me["may_create_projects"] is False
        assert (await client.get("/api/me", headers=planner)).json()["may_create_projects"]

        response = await client.post("/api/projects", json={"name": "P"}, headers=outsider)
        assert response.status_code == 403
        assert response.json()["detail"] == {"error": "projects_not_allowed"}

        project_id = (
            await client.post("/api/projects", json={"name": "P"}, headers=planner)
        ).json()["id"]
        # Leaving the group strands nothing: read, chat, rename, delete.
        assert (await client.get("/api/projects", headers=outsider)).json()[0]["id"] == project_id
        response = await client.post(
            "/api/conversations",
            json={"endpoint_id": "ep-1", "model": "test-model", "project_id": project_id},
            headers=outsider,
        )
        assert response.status_code == 201
        response = await client.put(
            f"/api/projects/{project_id}", json={"name": "Q"}, headers=outsider
        )
        assert response.status_code == 200
        response = await client.delete(f"/api/projects/{project_id}", headers=outsider | JSON)
        assert response.status_code == 204


def test_projects_group_empty_means_everyone() -> None:
    assert load_settings({}).projects_group == ""
    assert load_settings({"BUNGALOW_PROJECTS_GROUP": ""}).projects_group == ""
    assert load_settings({"BUNGALOW_PROJECTS_GROUP": "  "}).projects_group == ""
    assert load_settings({"BUNGALOW_PROJECTS_GROUP": " planners "}).projects_group == "planners"


async def test_empty_projects_group_lets_a_groupless_user_create(
    tmp_path: Path, fake_openai: CompactFake
) -> None:
    async with app_with(tmp_path, fake_openai, projects_group="") as (_, client):
        response = await client.post("/api/projects", json={"name": "P"}, headers=as_user("x"))
        assert response.status_code == 201


async def test_projects_per_owner_cap(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bungalow.routes import projects as project_routes

    monkeypatch.setattr(project_routes, "PROJECTS_PER_OWNER_MAX", 2)
    await new_project(client, "a")
    await new_project(client, "b")
    response = await client.post("/api/projects", json={"name": "c"}, headers=as_user("alice"))
    assert response.status_code == 422
    await new_project(client, "c", uid="bob")  # per owner


# --- chats in a project ---------------------------------------------------------


async def test_project_chats_are_numbered_and_kept_out_of_the_simple_list(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project_id = await new_project(client)
    simple = await new_chat(client, None)
    first = await new_chat(client, project_id)
    second = await new_chat(client, project_id)
    assert simple["project_id"] is None and simple["project_number"] is None
    assert (first["project_id"], first["project_number"]) == (project_id, 1)
    assert second["project_number"] == 2

    listed = (await client.get("/api/conversations", headers=as_user("alice"))).json()
    assert [c["id"] for c in listed] == [simple["id"]]
    response = await client.get(
        f"/api/projects/{project_id}/conversations", headers=as_user("alice")
    )
    assert [c["id"] for c in response.json()] == [second["id"], first["id"]]

    # A number is never reused, even once its chat is gone.
    response = await client.delete(
        f"/api/conversations/{second['id']}", headers=as_user("alice") | JSON
    )
    assert response.status_code == 204
    assert (await new_chat(client, project_id))["project_number"] == 3
    # Numbers count per project.
    other = await new_project(client, "Other")
    assert (await new_chat(client, other))["project_number"] == 1

    db = await connect(db_path(app.state.settings.data_dir))
    try:
        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute(
                "UPDATE conversations SET project_number = 1 WHERE project_number = 3"
                " AND project_id = ?",
                (project_id,),
            )
    finally:
        await db.close()


async def test_meta_answers_either_kind_owner_only(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project_id = await new_project(client)
    chat = await new_chat(client, project_id)
    simple = await new_chat(client, None)
    for row in (chat, simple):
        path = f"/api/conversations/{row['id']}/meta"
        assert (await client.get(path, headers=as_user("alice"))).json() == row
        assert (await client.get(path, headers=as_user("bob"))).status_code == 404


async def test_unknown_project_refuses_the_chat(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model", "project_id": "nope"},
        headers=as_user("alice"),
    )
    assert response.status_code == 404


# --- the system message --------------------------------------------------------------


async def test_a_project_chat_sends_exactly_its_own_prompt(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """Nothing is layered around a project chat's prompt: with one, the
    system message is that text alone; without one, there is none — the
    same as a Simple chat."""
    await seed_model(app)
    project_id = await new_project(client)
    prompted = await new_chat(client, project_id, system_prompt=PROMPT)
    bare = await new_chat(client, project_id)
    assert (await send(client, prompted["id"], "hi")).status_code == 201
    assert system_of(fake_openai.last_body()) == PROMPT["body"]
    assert (await send(client, bare["id"], "hi")).status_code == 201
    assert fake_openai.last_body()["messages"][0]["role"] == "user"
    out = await detail(client, prompted["id"])
    assert out["project"] == {"id": project_id, "name": "Garden", "number": 1, "encrypted": False}
    assert out["system_prompt"] == PROMPT["body"]
    assert "system" not in out and "prefix_changed" not in out
    assert set(out["messages"][-1]) >= {"prompt_tokens"}
    assert "prefix_hash" not in out["messages"][-1]
    simple = await new_chat(client, None)
    assert (await detail(client, simple["id"]))["project"] is None


# --- deletion -----------------------------------------------------------------------------


async def test_delete_project_removes_chats_and_files(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project_id = await new_project(client)
    keep = await new_chat(client, None)
    chat = await new_chat(client, project_id)
    upload = await upload_attachment(client, b"notes", filename="n.txt")
    response = await client.post(
        f"/api/conversations/{chat['id']}/messages",
        json={"content": "read this", "attachment_ids": [upload["id"]]},
        headers=as_user("alice"),
    )
    assert response.status_code == 201
    data_dir = app.state.settings.data_dir
    db = await connect(db_path(data_dir))
    try:
        cursor = await db.execute("SELECT stored_path FROM attachments")
        stored = (data_dir / (await cursor.fetchone())["stored_path"])
    finally:
        await db.close()
    assert stored.exists()

    response = await client.delete(f"/api/projects/{project_id}", headers=as_user("alice") | JSON)
    assert response.status_code == 204
    assert not stored.exists()
    db = await connect(db_path(data_dir))
    try:
        for table, where in [
            ("projects", "1"),
            ("attachments", "1"),
            ("conversations", "project_id IS NOT NULL"),
            ("messages", f"conversation_id = '{chat['id']}'"),
        ]:
            cursor = await db.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}")
            assert (await cursor.fetchone())[0] == 0, table
    finally:
        await db.close()
    assert (await detail(client, keep["id"]))["id"] == keep["id"]
    response = await client.get(f"/api/projects/{project_id}", headers=as_user("alice"))
    assert response.status_code == 404


async def test_delete_project_winds_down_every_chat_at_once(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: CompactFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two chats mid-reply: both are cancelled (their subscribers get the
    ``cancelled`` terminal) before the rows go, and the wind-downs overlap
    rather than running one after the other."""
    await seed_model(app)
    project_id = await new_project(client)
    first = await new_chat(client, project_id)
    second = await new_chat(client, project_id)
    fake_openai.gate_after = 1
    fake_openai.script_stream(["never"])
    fake_openai.script_stream(["lands"])
    sends = [
        asyncio.create_task(
            client.post(
                f"/api/conversations/{chat['id']}/messages",
                json={"content": "go", "stream": True},
                headers=as_user("alice"),
            )
        )
        for chat in (first, second)
    ]
    try:

        async def both_parked() -> bool:
            return all(hub.get(chat["id"]) is not None for chat in (first, second)) and (
                len(fake_openai.completion_bodies()) == 2
            )

        await wait_for(both_parked)
        await wait_upstream_completion_called(fake_openai)
        in_flight = 0
        overlapped = False
        real = hub.wind_down

        async def counting(conversation_id: str, **kwargs: Any) -> bool:
            nonlocal in_flight, overlapped
            in_flight += 1
            overlapped = overlapped or in_flight > 1
            await asyncio.sleep(0.01)
            try:
                return await real(conversation_id, **kwargs)
            finally:
                in_flight -= 1

        monkeypatch.setattr(hub, "wind_down", counting)
        response = await client.delete(
            f"/api/projects/{project_id}", headers=as_user("alice") | JSON
        )
        assert response.status_code == 204
        assert overlapped
    finally:
        fake_openai.gate.set()
    for task in sends:
        events = sse_events((await task).text)
        assert events[-1]["type"] == "cancelled"


# --- migration --------------------------------------------------------------------------------


async def _database_at(tmp_path: Path, version: int) -> Path:
    import shutil

    from bungalow.db import MIGRATIONS_DIR, run_migrations

    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("0[01][0-9]_*.sql")):
        if int(file.name[:3]) <= version:
            shutil.copy(file, older / file.name)
    db_file = tmp_path / "b.db"
    await run_migrations(db_file, older)
    return db_file


async def test_migrations_014_015_leave_existing_rows_simple(tmp_path: Path) -> None:
    from bungalow.db import run_migrations

    db_file = await _database_at(tmp_path, 13)
    db = await connect(db_file)
    try:
        await db.execute(
            "INSERT INTO users (uid, username, is_seen_admin, last_seen) VALUES ('u', 'u', 0, 't')"
        )
        await db.execute(
            "INSERT INTO endpoints (id, name, base_url, created_at) VALUES ('e', 'E', 'x', 't')"
        )
        await db.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
            " updated_at) VALUES ('c', 'u', 'e', 'm', 'T', 't', 't')"
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at)"
            " VALUES ('m', 'c', 'assistant', 'hi', 't')"
        )
        await db.commit()
    finally:
        await db.close()
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == 33
        cursor = await db.execute("SELECT project_id, project_number FROM conversations")
        assert tuple(await cursor.fetchone()) == (None, None)
        cursor = await db.execute("SELECT content FROM messages")
        assert (await cursor.fetchone())[0] == "hi"
        cursor = await db.execute("PRAGMA integrity_check")
        assert (await cursor.fetchone())[0] == "ok"
        cursor = await db.execute("PRAGMA foreign_key_check")
        assert await cursor.fetchall() == []
    finally:
        await db.close()


async def test_migration_015_drops_the_instructions_keeping_projects_and_chats(
    tmp_path: Path,
) -> None:
    """A database that ran 014 and has a project with saved instructions and
    a stamped reply: 015 drops the instructions, the stored preambles and the
    stamps, and keeps the project, its chat and the messages."""
    from bungalow.db import run_migrations

    db_file = await _database_at(tmp_path, 14)
    db = await connect(db_file)
    try:
        await db.execute(
            "INSERT INTO users (uid, username, is_seen_admin, last_seen) VALUES ('u', 'u', 0, 't')"
        )
        await db.execute(
            "INSERT INTO endpoints (id, name, base_url, created_at) VALUES ('e', 'E', 'x', 't')"
        )
        await db.execute(
            "INSERT INTO projects (id, owner_uid, name, next_chat_number, instructions_version,"
            " created_at, updated_at) VALUES ('p', 'u', 'Garden', 2, 1, 't', 't')"
        )
        await db.execute(
            "INSERT INTO project_instructions (project_id, version, body, created_at)"
            " VALUES ('p', 1, 'rules', 't')"
        )
        await db.execute(
            "INSERT INTO system_prefixes (hash, preamble_version, preamble, created_at)"
            " VALUES ('h', 1, 'preamble', 't')"
        )
        await db.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, project_id,"
            " project_number, created_at, updated_at)"
            " VALUES ('c', 'u', 'e', 'm', 'T', 'p', 1, 't', 't')"
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, instructions_version,"
            " prefix_hash, created_at) VALUES ('m', 'c', 'assistant', 'hi', 1, 'h', 't')"
        )
        await db.commit()
    finally:
        await db.close()
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == 33
        cursor = await db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        tables = {row[0] for row in await cursor.fetchall()}
        assert "projects" in tables
        assert not {"project_instructions", "system_prefixes"} & tables
        cursor = await db.execute("PRAGMA table_info(projects)")
        assert "instructions_version" not in {row["name"] for row in await cursor.fetchall()}
        cursor = await db.execute("PRAGMA table_info(messages)")
        columns = {row["name"] for row in await cursor.fetchall()}
        assert not {"instructions_version", "prefix_hash"} & columns
        cursor = await db.execute("SELECT name, next_chat_number FROM projects")
        assert tuple(await cursor.fetchone()) == ("Garden", 2)
        cursor = await db.execute("SELECT project_id, project_number FROM conversations")
        assert tuple(await cursor.fetchone()) == ("p", 1)
        cursor = await db.execute("SELECT content FROM messages")
        assert (await cursor.fetchone())[0] == "hi"
        cursor = await db.execute("PRAGMA integrity_check")
        assert (await cursor.fetchone())[0] == "ok"
        cursor = await db.execute("PRAGMA foreign_key_check")
        assert await cursor.fetchall() == []
    finally:
        await db.close()


# --- the file store (M9.2a) --------------------------------------------------------------


async def put_file(
    client: httpx.AsyncClient,
    project_id: str,
    data: bytes,
    name: str,
    on_conflict: str = "ask",
) -> dict[str, Any]:
    response = await client.post(
        f"/api/projects/{project_id}/files",
        content=data,
        params={"on_conflict": on_conflict},
        headers=as_user("alice")
        | {
            "Content-Type": "application/octet-stream",
            "X-Bungalow-Upload": "1",
            "X-Bungalow-Filename": name,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["entry"]


async def test_delete_project_removes_its_files_and_keeps_shared_bytes(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Entries, versions (a hidden one included), blobs and their previews
    go with the project; a row referencing one of its versions is deleted
    FIRST (attachments reference versions with no ON DELETE, so the old
    order fails); bytes another project still uses stay."""
    from bungalow import filestore

    await seed_model(app)
    doomed = await new_project(client, "Doomed")
    kept = await new_project(client, "Kept")
    first = await put_file(client, doomed, b"version one", "a.txt")
    await put_file(client, doomed, b"version two", "a.txt", on_conflict="replace")
    await put_file(client, doomed, b"shared bytes", "same.txt")
    shared = await put_file(client, kept, b"shared bytes", "same.txt")
    data_dir = app.state.settings.data_dir
    db = await connect(db_path(data_dir))
    try:
        await db.execute(
            "UPDATE project_file_versions SET hidden_at = 't' WHERE id = ?",
            (first["latest"]["id"],),
        )
        await db.execute(
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, created_at, version_id) VALUES ('staged', NULL, 'alice', 'text',"
            " 'a.txt', 'text/plain', 11, NULL, 't', ?)",
            (first["latest"]["id"],),
        )
        await db.commit()
        cursor = await db.execute("SELECT id FROM file_blobs")
        blobs = {row[0] for row in await cursor.fetchall()}
        cursor = await db.execute(
            "SELECT blob_id FROM project_file_versions WHERE entry_id = ?", (shared["id"],)
        )
        shared_blob = (await cursor.fetchone())[0]
    finally:
        await db.close()
    assert len(blobs) == 3
    previews = {blob: filestore.preview_dir(data_dir, blob) for blob in blobs}
    for directory in previews.values():
        directory.mkdir(parents=True)
        (directory / "image-2048.png").write_bytes(b"p")

    response = await client.delete(f"/api/projects/{doomed}", headers=as_user("alice") | JSON)
    assert response.status_code == 204
    db = await connect(db_path(data_dir))
    try:
        for table, where in (
            ("project_entries", f"project_id = '{doomed}'"),
            ("project_file_versions", f"project_id = '{doomed}'"),
            ("attachments", "1"),
        ):
            cursor = await db.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}")
            assert (await cursor.fetchone())[0] == 0, table
        cursor = await db.execute("SELECT id FROM file_blobs")
        assert {row[0] for row in await cursor.fetchall()} == {shared_blob}
    finally:
        await db.close()
    for blob, directory in previews.items():
        alive = blob == shared_blob
        assert filestore.blob_path(data_dir, blob).exists() is alive
        assert directory.exists() is alive
    listing = await client.get(f"/api/projects/{kept}", headers=as_user("alice"))
    assert listing.status_code == 200


async def test_project_names_refuse_lone_surrogates(client: httpx.AsyncClient) -> None:
    body = b'{"name": "Garden\\ud800"}'
    response = await client.post(
        "/api/projects", content=body, headers=as_user("alice") | JSON
    )
    assert response.status_code == 422
    project_id = await new_project(client)
    response = await client.put(
        f"/api/projects/{project_id}", content=body, headers=as_user("alice") | JSON
    )
    assert response.status_code == 422


async def test_the_project_delete_summary_counts_what_goes(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Chats, files, folders and visible versions, and the distinct bytes
    no version outside the project uses."""
    await seed_model(app)
    doomed = await new_project(client, "Doomed")
    kept = await new_project(client, "Kept")
    await new_chat(client, doomed)
    await new_chat(client, doomed)
    await new_chat(client, kept)
    first = await put_file(client, doomed, b"aaa", "a.txt")
    await put_file(client, doomed, b"bbbb", "a.txt", on_conflict="replace")
    await put_file(client, doomed, b"shared", "s.txt")
    await put_file(client, kept, b"shared", "s.txt")
    docs = await client.post(
        f"/api/projects/{doomed}/folders", json={"name": "docs"}, headers=as_user("alice")
    )
    await client.post(
        f"/api/projects/{doomed}/folders",
        json={"parent_id": docs.json()["id"], "name": "sub"},
        headers=as_user("alice"),
    )
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(
            "UPDATE project_file_versions SET hidden_at = 't' WHERE id = ?",
            (first["latest"]["id"],),
        )
        await db.commit()
    finally:
        await db.close()
    response = await client.get(f"/api/projects/{doomed}/delete-summary", headers=as_user("alice"))
    assert response.status_code == 200
    # The hidden version isn't counted, but its bytes go with the project.
    assert response.json() == {
        "chats": 2,
        "files": 2,
        "folders": 2,
        "versions": 2,
        "bytes_freed": len(b"aaa") + len(b"bbbb"),
    }
    empty = await client.get(f"/api/projects/{kept}/delete-summary", headers=as_user("alice"))
    assert empty.json() == {"chats": 1, "files": 1, "folders": 0, "versions": 1, "bytes_freed": 0}
    foreign = await client.get(f"/api/projects/{doomed}/delete-summary", headers=as_user("bob"))
    assert (foreign.status_code, foreign.json()["detail"]) == (404, "project not found")


async def test_file_work_counts_as_project_activity(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """A folder made, a file renamed, restored, a version or a file
    deleted: each moves the project up the list."""
    project_id = await new_project(client, "Quiet")
    other = await new_project(client, "Busy")
    entry = await put_file(client, project_id, b"one", "a.txt")
    current = await put_file(client, project_id, b"two", "a.txt", on_conflict="replace")
    await put_file(client, project_id, b"three", "a.txt", on_conflict="replace")
    alice = as_user("alice")
    versions = f"/api/projects/{project_id}/files/{entry['id']}/versions"
    steps = [
        ("POST", f"/api/projects/{project_id}/folders", {"name": "docs"}),
        ("PUT", f"/api/projects/{project_id}/entries/{entry['id']}", {"name": "b.txt"}),
        ("POST", f"{versions}/{entry['latest']['id']}/restore", {}),
        ("DELETE", f"{versions}/{current['latest']['id']}", None),
        ("DELETE", f"/api/projects/{project_id}/entries/{entry['id']}", None),
    ]
    for method, path, body in steps:
        await client.put(f"/api/projects/{other}", json={"name": "Busy"}, headers=alice)
        listed = (await client.get("/api/projects", headers=alice)).json()
        assert listed[0]["id"] == other
        response = await client.request(method, path, json=body, headers=alice | JSON)
        assert response.status_code in (200, 201, 204), (method, path, response.text)
        listed = (await client.get("/api/projects", headers=alice)).json()
        assert listed[0]["id"] == project_id, (method, path)
