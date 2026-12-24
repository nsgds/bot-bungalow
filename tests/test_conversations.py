"""Conversation CRUD + title rule + non-streaming send (happy path and
rollback-to-draft), all through the HTTP surface with the fake upstream.

Schema guards stay at the top: the migrated schema is pinned column by
column at the current migration, and the app boots on a fresh data dir.

Also here: the send-failure wire (``code`` on the 502 body, the
``upstream_timeout`` vocabulary for a read timeout, a connect timeout staying
``upstream_unreachable``), the ``context_overflow`` object, and
``prompt_tokens`` on the buffered reply.

The per-model reasoning LEVEL on the send (the row's default when
null, each shape's fragment on the wire, 422 on an id the row lacks), the
detail's ``reasoning`` / effective ``reasoning_level`` / stale flag, the
replayed history under ``resend_reasoning`` and the fit re-check counting it.

The system-prompt snapshot — pinned at creation, visible on list/detail,
sent upstream as the leading ``system`` message (counted by the fit
re-check), unchanged by every later route and by library edits; a
conversation without one sends no ``system`` message at all.
"""

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from conftest import as_user, seed_model, seed_prompt
from fake_openai import FakeOpenAI
from fastapi import FastAPI

from bungalow import reasoning
from bungalow.db import connect, db_path, run_migrations
from bungalow.routes.prompts import BODY_MAX_CHARS, NAME_MAX_CHARS
from bungalow.turnrun import TITLE_MAX_CHARS

JSON = {"Content-Type": "application/json"}
SYSTEM = {"name": "House style", "body": "Answer briefly.\nUse British spelling."}


class ChatFlakyFake(FakeOpenAI):
    """FakeOpenAI with chat-only failure modes /v1/models cannot see:
    ``chat_down`` (endpoint dies between the availability probe and the send),
    ``chat_timeout`` (the configured upstream timeout expires — the hung-engine
    case; ``chat_timeout_exc`` picks ``ReadTimeout``, the default, or
    ``ConnectTimeout``), ``fail_echo`` (a 400 whose JSON body echoes the prompt back —
    escaped, the way real error bodies quote it), and ``fail_echo_headers`` (a
    gateway-style 400 error page that echoes the request headers,
    Authorization included)."""

    def __init__(self, models: list[str] | None = None) -> None:
        super().__init__(models)
        self.chat_down: bool = False
        self.chat_timeout: bool = False
        self.chat_timeout_exc: type[httpx.TimeoutException] = httpx.ReadTimeout
        self.fail_echo: bool = False
        self.fail_echo_headers: bool = False

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/chat/completions"):
            if self.chat_down:
                self.requests.append(request)
                raise httpx.ConnectError("chat is down", request=request)
            if self.chat_timeout:
                self.requests.append(request)
                raise self.chat_timeout_exc("upstream timeout", request=request)
            if self.fail_echo:
                self.requests.append(request)
                last = json.loads(request.content.decode())["messages"][-1]["content"]
                return httpx.Response(400, json={"error": {"message": f"invalid prompt: {last}"}})
            if self.fail_echo_headers:
                self.requests.append(request)
                headers = "\n".join(f"{k}: {v}" for k, v in request.headers.items())
                return httpx.Response(400, text=f"Bad request. Request headers:\n{headers}")
        return super()._handle(request)


@pytest.fixture
def fake_openai() -> ChatFlakyFake:
    return ChatFlakyFake(models=["test-model"])


async def create_conversation(
    client: httpx.AsyncClient,
    uid: str = "alice",
    endpoint_id: str = "ep-1",
    system_prompt: dict | None = None,
) -> dict:
    body: dict = {"endpoint_id": endpoint_id, "model": "test-model"}
    if system_prompt is not None:
        body["system_prompt"] = system_prompt
    response = await client.post("/api/conversations", json=body, headers=as_user(uid))
    assert response.status_code == 201, response.text
    return response.json()


async def detail_of(client: httpx.AsyncClient, conversation_id: str, uid: str = "alice") -> dict:
    response = await client.get(f"/api/conversations/{conversation_id}", headers=as_user(uid))
    assert response.status_code == 200
    return response.json()


async def send(
    client: httpx.AsyncClient,
    conversation_id: str,
    content: str,
    uid: str = "alice",
    **fields: object,
) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": content, **fields},
        headers=as_user(uid),
    )


# --- schema guards -----------------------------------------------------------


async def _columns(db_file: Path, table: str) -> set[str]:
    db = await connect(db_file)
    try:
        cursor = await db.execute(f"PRAGMA table_info({table})")
        return {row["name"] for row in await cursor.fetchall()}
    finally:
        await db.close()


async def test_migrations_create_m35_schema(tmp_path: Path) -> None:
    db_file = tmp_path / "t.db"
    await run_migrations(db_file)

    db = await connect(db_file)
    try:
        cursor = await db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row["name"] for row in await cursor.fetchall()}
        cursor = await db.execute("PRAGMA user_version")
        version = int((await cursor.fetchone())[0])
        cursor = await db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'attachments'"
        )
        attachment_indexes = {row["name"] for row in await cursor.fetchall()}
    finally:
        await db.close()
    assert {
        "users",
        "endpoints",
        "model_settings",
        "conversations",
        "messages",
        "attachments",
        "prompts",
        "user_settings",
        "wizard_runs",
        "app_settings",
        "projects",
        "file_blobs",
        "project_entries",
        "project_file_versions",
        "mail",
        "mail_chains",
        "mail_waits",
    } <= tables
    assert not {"project_instructions", "system_prefixes"} & tables  # dropped by 015
    # A fresh DB lands at the newest migration (029: encrypted projects; 026: removed endpoints and
    # the default output cap; 025: how a reply's answer
    # ended; 024: when the Files tab was
    # seen; 023: seen chats, automatic turns, budgets and pauses; 022:
    # chains and what a request waits on; 021: mail between chats; 020:
    # tool writes; 019: tool pictures; 018: tool turns; 017: the attachment
    # copy size; 016: the project file store; 015: no project instructions;
    # 014: projects; 013: title_origin; 012: app_settings; 011: PDF pages;
    # 010: the text settings; 009: the context_probes table); 006, 008 and
    # 015 drop columns.
    assert version == 33
    # 005 drops the M2 partial index the janitor's query never used; the
    # message_id index it does use stays.
    assert "idx_attachments_message" in attachment_indexes
    assert "idx_attachments_orphans" not in attachment_indexes

    # M4 subset guard on columns: the snapshot pair and the compaction
    # triple on conversations, prompt_tokens on messages, nothing further.
    conv_cols = await _columns(db_file, "conversations")
    assert {
        "id",
        "user_uid",
        "endpoint_id",
        "model",
        "title",
        "title_origin",
        "system_prompt",
        "system_prompt_name",
        "draft",
        "composer_prefs",
        "summary",
        "summary_upto_message_id",
        "summary_created_at",
        "project_id",
        "project_number",
        "created_at",
        "updated_at",
        "seen_at",
        "forked_from",  # 027
        "forked_from_number",
        "forked_from_title",
        "forked_at",
        "fork_note_sent",
        "fork_note_received",
    } == conv_cols
    assert await _columns(db_file, "prompts") == {
        "id",
        "owner_uid",
        "name",
        "body",
        "created_at",
        "updated_at",
    }
    # No user-level reasoning default (shape-dependent); 010 added the
    # body face and text size beside the scheme.
    assert await _columns(db_file, "user_settings") == {
        "uid",
        "color_scheme",
        "font",
        "text_size",
        "default_streaming",
        "updated_at",
    }
    msg_cols = await _columns(db_file, "messages")
    assert msg_cols == {
        "id",
        "conversation_id",
        "role",
        "content",
        "reasoning",
        "reasoning_enabled",
        "reasoning_level",
        "streamed",
        "long_response",
        "prompt_tokens",
        "raw_write_excess",
        "created_at",
        "turn_id",
        "tool_calls",
        "tool_call_id",
        "tool_name",
        "tool_status",
        "tool_summary",
        "tools_hash",
        "tools_est",
        "turn_end",
        "chain_id",
        "origin",
        "finish_reason",
        "copied_from",  # 027
        "copied_model",  # 028
    }
    # The M1 fragment pair is gone from both tables (per-model struct instead).
    endpoint_cols = await _columns(db_file, "endpoints")
    assert endpoint_cols == {
        "id",
        "name",
        "base_url",
        "api_key",
        "output_cap_param",
        "send_include_usage",
        "created_at",
        "removed_at",  # 026
    }
    settings_cols = await _columns(db_file, "model_settings")
    assert settings_cols == {
        "id",
        "endpoint_id",
        "model",
        "enabled",
        "context_length",
        "vision",
        "max_output_tokens",
        "max_output_is_default",  # 026
        "display_name",
        "reasoning_shape",
        "reasoning_levels",
        "reasoning_default",
        "reasoning_fragments",
        "resend_reasoning",
        "tools",
        "tool_pictures",
        "picture_tokens",
    }
    assert await _columns(db_file, "wizard_runs") == {
        "endpoint_id",
        "model",
        "ran_at",
        "report",
        "proposed",
        "unmeasured",
    }


async def test_m35_struct_defaults(tmp_path: Path) -> None:
    """A bare model_settings insert (no struct given) is the Always on
    preset — no control, plain requests — and a bare message row has no
    level (the pre-M3.5 marker); the M1 toggle snapshots still default to
    0."""
    db_file = tmp_path / "t.db"
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        await db.execute(
            "INSERT INTO endpoints (id, name, base_url, created_at) VALUES ('e', 'n', 'u', 't')"
        )
        await db.execute(
            "INSERT INTO model_settings (id, endpoint_id, model, context_length)"
            " VALUES ('m', 'e', 'mod', 8192)"
        )
        await db.execute(
            "INSERT INTO users (uid, username, is_seen_admin, last_seen) VALUES ('u', 'u', 0, 't')"
        )
        await db.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
            " updated_at) VALUES ('c', 'u', 'e', 'mod', 't', 't', 't')"
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at)"
            " VALUES ('msg', 'c', 'user', 'hi', 't')"
        )
        await db.commit()
        cursor = await db.execute("SELECT * FROM model_settings")
        row = await cursor.fetchone()
        assert reasoning.config_from_row(row) == reasoning.ALWAYS_ON
        assert (row["reasoning_shape"], row["reasoning_default"], row["resend_reasoning"]) == (
            "none",
            "on",
            0,
        )
        cursor = await db.execute(
            "SELECT reasoning, reasoning_enabled, reasoning_level, streamed, long_response"
            " FROM messages"
        )
        assert tuple(await cursor.fetchone()) == (None, 0, None, 0, 0)
    finally:
        await db.close()


async def test_m3_migration_defaults(tmp_path: Path) -> None:
    """005 must leave existing conversations without a snapshot (NULL pair),
    key the library on users (FK), and give user_settings the shipped
    defaults: streaming on, the default scheme."""
    db_file = tmp_path / "t.db"
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        await db.execute(
            "INSERT INTO users (uid, username, is_seen_admin, last_seen) VALUES ('u', 'u', 0, 't')"
        )
        await db.execute(
            "INSERT INTO endpoints (id, name, base_url, created_at) VALUES ('e', 'n', 'u', 't')"
        )
        await db.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
            " updated_at) VALUES ('c', 'u', 'e', 'm', 't', 't', 't')"
        )
        await db.execute("INSERT INTO user_settings (uid, updated_at) VALUES ('u', 't')")
        await db.commit()
        cursor = await db.execute("SELECT system_prompt, system_prompt_name FROM conversations")
        assert tuple(await cursor.fetchone()) == (None, None)
        cursor = await db.execute("SELECT * FROM user_settings")
        row = await cursor.fetchone()
        assert (row["color_scheme"], row["default_streaming"]) == ("lavender-light", 1)
        with pytest.raises(sqlite3.IntegrityError):  # owner must exist
            await db.execute(
                "INSERT INTO prompts (id, owner_uid, name, body, created_at, updated_at)"
                " VALUES ('p', 'ghost', 'n', 'b', 't', 't')"
            )
    finally:
        await db.close()


async def test_migrations_are_idempotent(tmp_path: Path) -> None:
    db_file = tmp_path / "t.db"
    await run_migrations(db_file)
    await run_migrations(db_file)  # second run applies nothing, raises nothing


async def test_migrations_race_two_processes(tmp_path: Path) -> None:
    """Two workers starting on the same empty DB must both come up: the lock
    is taken before user_version is read, so the loser waits then skips."""
    db_file = tmp_path / "t.db"
    await asyncio.gather(run_migrations(db_file), run_migrations(db_file))
    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA user_version")
        row = await cursor.fetchone()
        assert row is not None and int(row[0]) >= 1
        cursor = await db.execute("SELECT COUNT(*) AS n FROM users")
        assert (await cursor.fetchone())["n"] == 0
    finally:
        await db.close()


async def test_app_boots_and_migrates(app: FastAPI) -> None:
    assert db_path(app.state.settings.data_dir).is_file()


# --- CRUD --------------------------------------------------------------------


async def test_list_starts_empty(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/conversations", headers=as_user("alice"))
    assert response.status_code == 200
    assert response.json() == []


async def test_create_requires_enabled_settings_row(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app, enabled=False)
    body = {"endpoint_id": "ep-1", "model": "test-model"}
    response = await client.post("/api/conversations", json=body, headers=as_user("alice"))
    assert response.status_code == 422

    unknown = {"endpoint_id": "ep-1", "model": "no-such-model"}
    response = await client.post("/api/conversations", json=unknown, headers=as_user("alice"))
    assert response.status_code == 422


async def test_create_and_get(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation = await create_conversation(client)
    assert conversation["endpoint_id"] == "ep-1"
    assert conversation["model"] == "test-model"
    assert conversation["title"] == "New conversation"
    assert conversation["created_at"] == conversation["updated_at"]

    response = await client.get(
        f"/api/conversations/{conversation['id']}", headers=as_user("alice")
    )
    assert response.status_code == 200
    detail = response.json()
    assert detail["id"] == conversation["id"]
    assert detail["messages"] == []


async def test_list_most_recently_updated_first(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    first = await create_conversation(client)
    second = await create_conversation(client)

    response = await client.get("/api/conversations", headers=as_user("alice"))
    assert [c["id"] for c in response.json()] == [second["id"], first["id"]]

    # A send bumps updated_at, so the older conversation surfaces.
    response = await client.post(
        f"/api/conversations/{first['id']}/messages",
        json={"content": "hi"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201
    response = await client.get("/api/conversations", headers=as_user("alice"))
    assert [c["id"] for c in response.json()] == [first["id"], second["id"]]


async def test_rename(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation = await create_conversation(client)
    response = await client.put(
        f"/api/conversations/{conversation['id']}",
        json={"title": "Better name"},
        headers=as_user("alice"),
    )
    assert response.status_code == 200
    assert response.json()["title"] == "Better name"

    response = await client.put(
        f"/api/conversations/{conversation['id']}",
        json={"title": "   "},
        headers=as_user("alice"),
    )
    assert response.status_code == 422


async def test_rename_title_bound(app: FastAPI, client: httpx.AsyncClient) -> None:
    """M3.5: TITLE_MAX_CHARS after strip — surrounding whitespace does not
    count, one character more is a 422 and the stored title is untouched."""
    await seed_model(app)
    conversation = await create_conversation(client)
    url = f"/api/conversations/{conversation['id']}"
    longest = "t" * TITLE_MAX_CHARS
    response = await client.put(url, json={"title": f"  {longest}  "}, headers=as_user("alice"))
    assert response.status_code == 200, response.text
    assert response.json()["title"] == longest
    response = await client.put(url, json={"title": longest + "!"}, headers=as_user("alice"))
    assert response.status_code == 422
    assert f"at most {TITLE_MAX_CHARS} characters" in response.json()["detail"][0]["msg"]
    assert (await detail_of(client, conversation["id"]))["title"] == longest


async def test_delete_cascades_messages(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation = await create_conversation(client)
    await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "hello"},
        headers=as_user("alice"),
    )

    response = await client.delete(
        f"/api/conversations/{conversation['id']}", headers=as_user("alice") | JSON
    )
    assert response.status_code == 204
    response = await client.get(
        f"/api/conversations/{conversation['id']}", headers=as_user("alice")
    )
    assert response.status_code == 404

    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ?",
            (conversation["id"],),
        )
        row = await cursor.fetchone()
        assert row["n"] == 0
    finally:
        await db.close()


# --- title rule --------------------------------------------------------------


async def test_title_from_first_message_truncated(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation = await create_conversation(client)
    long_content = "x" * 100
    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": long_content},
        headers=as_user("alice"),
    )
    assert response.status_code == 201

    response = await client.get(
        f"/api/conversations/{conversation['id']}", headers=as_user("alice")
    )
    title = response.json()["title"]
    assert title == "x" * 60

    # Second message never retitles.
    await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "something else"},
        headers=as_user("alice"),
    )
    response = await client.get(
        f"/api/conversations/{conversation['id']}", headers=as_user("alice")
    )
    assert response.json()["title"] == title


async def _title_origin(app: FastAPI, conversation_id: str) -> str:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute(
            "SELECT title_origin FROM conversations WHERE id = ?", (conversation_id,)
        )
        return (await cursor.fetchone())["title_origin"]
    finally:
        await db.close()


async def _create_titled(client: httpx.AsyncClient, title: str | None) -> httpx.Response:
    return await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model", "title": title},
        headers=as_user("alice"),
    )


async def test_typed_title_at_creation_survives_the_first_reply(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    response = await _create_titled(client, "  Soup ideas  ")
    assert response.status_code == 201, response.text
    conversation = response.json()
    assert conversation["title"] == "Soup ideas"
    assert await _title_origin(app, conversation["id"]) == "user"
    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "what goes with leeks?"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201
    assert (await detail_of(client, conversation["id"]))["title"] == "Soup ideas"


async def test_blank_or_omitted_title_is_automatic(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    for title in (None, "", "   "):
        response = await _create_titled(client, title)
        assert response.status_code == 201, response.text
        conversation = response.json()
        assert conversation["title"] == "New conversation"
        assert await _title_origin(app, conversation["id"]) == "auto"
        await client.post(
            f"/api/conversations/{conversation['id']}/messages",
            json={"content": "first words"},
            headers=as_user("alice"),
        )
        assert (await detail_of(client, conversation["id"]))["title"] == "first words"


async def test_typed_title_bound_at_creation(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    longest = "t" * TITLE_MAX_CHARS
    response = await _create_titled(client, f" {longest} ")
    assert response.status_code == 201, response.text
    assert response.json()["title"] == longest
    response = await _create_titled(client, longest + "!")
    assert response.status_code == 422
    assert f"at most {TITLE_MAX_CHARS} characters" in response.json()["detail"][0]["msg"]


async def test_a_title_typed_as_the_placeholder_is_never_auto_titled(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """The guard reads title_origin, not the text: a user may name a chat
    "New conversation" and keep that name."""
    await seed_model(app)
    conversation = (await _create_titled(client, "New conversation")).json()
    assert await _title_origin(app, conversation["id"]) == "user"
    await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "hello there"},
        headers=as_user("alice"),
    )
    assert (await detail_of(client, conversation["id"]))["title"] == "New conversation"


async def test_rename_marks_the_title_typed(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation = await create_conversation(client)
    assert await _title_origin(app, conversation["id"]) == "auto"
    response = await client.put(
        f"/api/conversations/{conversation['id']}",
        json={"title": "New conversation"},
        headers=as_user("alice"),
    )
    assert response.status_code == 200
    assert await _title_origin(app, conversation["id"]) == "user"
    await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "does not retitle"},
        headers=as_user("alice"),
    )
    assert (await detail_of(client, conversation["id"]))["title"] == "New conversation"


# --- send --------------------------------------------------------------------


async def test_send_happy_path(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    await seed_model(app)
    conversation = await create_conversation(client)
    # Always-stream: even a stream=false send hits the fake streamed.
    fake_openai.script_stream(["Hello back!"], finish_reason="stop")

    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "Hello there"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201
    result = response.json()
    assert result["user_message"]["role"] == "user"
    assert result["user_message"]["content"] == "Hello there"
    assert result["assistant_message"]["role"] == "assistant"
    assert result["assistant_message"]["content"] == "Hello back!"
    assert result["assistant_message"]["finish_reason"] == "stop"

    sent = fake_openai.last_body()
    assert sent["model"] == "test-model"
    assert sent["messages"] == [{"role": "user", "content": "Hello there"}]

    # Second turn relays the FULL history.
    fake_openai.script_stream(["Turn two"])
    await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "And again"},
        headers=as_user("alice"),
    )
    sent = fake_openai.last_body()
    assert [m["content"] for m in sent["messages"]] == [
        "Hello there",
        "Hello back!",
        "And again",
    ]

    response = await client.get(
        f"/api/conversations/{conversation['id']}", headers=as_user("alice")
    )
    roles = [m["role"] for m in response.json()["messages"]]
    assert roles == ["user", "assistant", "user", "assistant"]


async def test_send_empty_content_is_422(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation = await create_conversation(client)
    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "   "},
        headers=as_user("alice"),
    )
    assert response.status_code == 422


async def test_send_upstream_rejected_rolls_back_to_draft(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    await seed_model(app)
    conversation = await create_conversation(client)
    fake_openai.fail_status = 503

    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "Doomed message"},
        headers=as_user("alice"),
    )
    assert response.status_code == 502
    body = response.json()
    assert body["draft"] == "Doomed message"
    # Structured failure shape: the client keys availability on error+status.
    assert body["error"] == "upstream_rejected"
    assert body["status"] == 503
    # Generic detail: the upstream body is never relayed.
    assert body["detail"] == "upstream rejected (503)"

    # The user message did not survive, and the title never changed.
    response = await client.get(
        f"/api/conversations/{conversation['id']}", headers=as_user("alice")
    )
    detail = response.json()
    assert detail["messages"] == []
    assert detail["title"] == "New conversation"

    # Recovery: the same content sends cleanly once upstream is back.
    fake_openai.fail_status = None
    fake_openai.script("Recovered")
    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "Doomed message"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201
    response = await client.get(
        f"/api/conversations/{conversation['id']}", headers=as_user("alice")
    )
    assert len(response.json()["messages"]) == 2


async def test_send_failure_detail_never_echoes_the_prompt(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """Upstream error bodies can quote the prompt back; the 502 must not —
    including the JSON-escaped echo (\\n, \\") a verbatim substring check
    would miss."""
    await seed_model(app)
    conversation = await create_conversation(client)
    fake_openai.fail_echo = True

    secret = 'line one\nline "two" of my secret message'
    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": secret},
        headers=as_user("alice"),
    )
    assert response.status_code == 502
    body = response.json()
    assert body["draft"] == secret
    for fragment in ("line one", "line \\\"two\\\"", "secret message"):
        assert fragment not in str(body["detail"])
        assert fragment not in str(body["error"])


async def test_send_failure_never_relays_upstream_body(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """A gateway error page can echo request headers — the endpoint api_key
    among them. No upstream body byte may reach the (non-admin) client."""
    await seed_model(app, api_key="sk-supersecret-endpoint-key")
    conversation = await create_conversation(client)
    fake_openai.fail_echo_headers = True

    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "hello"},
        headers=as_user("alice"),
    )
    assert response.status_code == 502
    assert "sk-supersecret-endpoint-key" not in response.text
    assert "Request headers" not in response.text
    assert response.json()["detail"] == "upstream rejected (400)"


async def test_send_unexpected_exception_still_rolls_back(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rollback-to-draft contract is not upstream-specific: any failure
    between the user-message commit and the assistant commit must delete the
    just-persisted user message before re-raising."""
    await seed_model(app)
    conversation = await create_conversation(client)

    async def explode(*args: object, **kwargs: object) -> AsyncIterator[dict]:
        raise RuntimeError("database is locked")  # stand-in for sqlite/etc faults
        yield {}  # unreachable; makes this an async generator like the real one

    monkeypatch.setattr(
        "bungalow.routes.conversations.upstream.chat_completion_stream", explode
    )
    with pytest.raises(RuntimeError):
        await client.post(
            f"/api/conversations/{conversation['id']}/messages",
            json={"content": "orphan candidate"},
            headers=as_user("alice"),
        )
    monkeypatch.undo()

    response = await client.get(
        f"/api/conversations/{conversation['id']}", headers=as_user("alice")
    )
    assert response.json()["messages"] == []


async def test_send_read_timeout_is_upstream_timeout_not_unreachable(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """M4: a READ timeout rolls back like any upstream failure but is its
    own error — the host was reached, so the client must neither flip
    availability nor say "start the model" (a long prefill looks exactly
    like this)."""
    await seed_model(app)
    conversation = await create_conversation(client)
    fake_openai.chat_timeout = True

    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "Never answered"},
        headers=as_user("alice"),
    )
    assert response.status_code == 502
    assert response.json() == {
        "error": "upstream_timeout",
        "status": None,
        "code": None,
        "detail": "the model was reached but did not answer in time",
        "draft": "Never answered",
        "steps": 0,
    }
    response = await client.get(
        f"/api/conversations/{conversation['id']}", headers=as_user("alice")
    )
    assert response.json()["messages"] == []


async def test_send_connect_timeout_stays_upstream_unreachable(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """The other half of the split: a CONNECT timeout means the host never
    answered — definitive, the M1 vocabulary (the client's availability
    mapping flips on it), with the timeout still named in the detail."""
    await seed_model(app)
    conversation = await create_conversation(client)
    fake_openai.chat_timeout = True
    fake_openai.chat_timeout_exc = httpx.ConnectTimeout

    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "Never connected"},
        headers=as_user("alice"),
    )
    assert response.status_code == 502
    assert response.json() == {
        "error": "upstream_unreachable",
        "status": None,
        "code": None,
        "detail": "timed out connecting to the endpoint",
        "draft": "Never connected",
        "steps": 0,
    }
    assert (await detail_of(client, conversation["id"]))["messages"] == []


async def test_send_rejection_carries_the_gateway_code(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """A router's ``{"error": {"code": ...}}`` body reaches the client as
    ``code`` — the token only, the body text still never relayed — so a 503
    ``model_not_running`` can be told from any other 503. No code, or one
    that is not an identifier token, reads as null."""
    await seed_model(app)
    conversation = await create_conversation(client)
    fake_openai.fail_status = 503
    fake_openai.fail_body = {
        "error": {"code": "model_not_running", "message": "start it: Never sent"}
    }
    response = await send(client, conversation["id"], "Never sent")
    assert response.status_code == 502
    body = response.json()
    assert (body["error"], body["status"], body["code"]) == (
        "upstream_rejected",
        503,
        "model_not_running",
    )
    assert body["detail"] == "upstream rejected (503)"
    assert "start it" not in response.text

    fake_openai.fail_body = {"error": {"code": "not a token: Never sent"}}
    assert (await send(client, conversation["id"], "Never sent")).json()["code"] is None
    fake_openai.fail_body = {"error": {"code": 503}}
    assert (await send(client, conversation["id"], "Never sent")).json()["code"] is None
    fake_openai.fail_body = None
    assert (await send(client, conversation["id"], "Never sent")).json()["code"] is None


async def test_send_unreachable_mid_send_rolls_back_to_draft(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """Endpoint listed the model but died at the completion call: the
    pre-send availability probe passes, the send itself fails."""
    await seed_model(app)
    conversation = await create_conversation(client)
    fake_openai.chat_down = True

    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "Lost to the void"},
        headers=as_user("alice"),
    )
    assert response.status_code == 502
    body = response.json()
    assert body["draft"] == "Lost to the void"

    response = await client.get(
        f"/api/conversations/{conversation['id']}", headers=as_user("alice")
    )
    assert response.json()["messages"] == []


# --- system prompt ------------------------------------------------------


async def test_create_with_snapshot_shows_on_list_and_detail(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    with_prompt = await create_conversation(client, system_prompt=SYSTEM)
    assert with_prompt["system_prompt_name"] == "House style"
    assert "system_prompt" not in with_prompt  # the text is on the detail only
    without = await create_conversation(client)
    assert without["system_prompt_name"] is None
    explicit_null = await create_conversation(client, system_prompt=None)
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model", "system_prompt": None},
        headers=as_user("alice"),
    )
    assert response.status_code == 201 and response.json()["system_prompt_name"] is None

    response = await client.get("/api/conversations", headers=as_user("alice"))
    names = {c["id"]: c["system_prompt_name"] for c in response.json()}
    assert names[with_prompt["id"]] == "House style"
    assert names[without["id"]] is None and names[explicit_null["id"]] is None

    detail = await detail_of(client, with_prompt["id"])
    assert detail["system_prompt"] == SYSTEM["body"]
    assert detail["system_prompt_name"] == "House style"
    detail = await detail_of(client, without["id"])
    assert detail["system_prompt"] is None and detail["system_prompt_name"] is None


async def test_snapshot_bounds_are_422_and_nothing_is_created(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    rejected = [
        {"name": "", "body": "ok"},
        {"name": "   ", "body": "ok"},
        {"name": "n" * (NAME_MAX_CHARS + 1), "body": "ok"},
        {"name": "ok", "body": ""},
        {"name": "ok", "body": "b" * (BODY_MAX_CHARS + 1)},
        {"name": "ok"},
        {"body": "ok"},
        "just a string",
    ]
    for prompt in rejected:
        response = await client.post(
            "/api/conversations",
            json={"endpoint_id": "ep-1", "model": "test-model", "system_prompt": prompt},
            headers=as_user("alice"),
        )
        assert response.status_code == 422, prompt
    response = await client.get("/api/conversations", headers=as_user("alice"))
    assert response.json() == []

    # Edges, and the name is stored stripped while the body stays verbatim.
    edge = {"name": "  " + "n" * NAME_MAX_CHARS + "  ", "body": " " + "b" * (BODY_MAX_CHARS - 1)}
    created = await create_conversation(client, system_prompt=edge)
    assert created["system_prompt_name"] == "n" * NAME_MAX_CHARS
    assert (await detail_of(client, created["id"]))["system_prompt"] == edge["body"]


async def test_history_leads_with_the_system_message(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """The snapshot is the FIRST upstream message on every turn, exactly
    once; a conversation without one sends no system role at all."""
    await seed_model(app)
    conversation = await create_conversation(client, system_prompt=SYSTEM)
    fake_openai.script_stream(["Hello back!"])
    assert (await send(client, conversation["id"], "Hello there")).status_code == 201
    assert fake_openai.last_body()["messages"] == [
        {"role": "system", "content": SYSTEM["body"]},
        {"role": "user", "content": "Hello there"},
    ]
    fake_openai.script_stream(["Turn two"])
    assert (await send(client, conversation["id"], "And again")).status_code == 201
    sent = fake_openai.last_body()["messages"]
    assert [(m["role"], m["content"]) for m in sent] == [
        ("system", SYSTEM["body"]),
        ("user", "Hello there"),
        ("assistant", "Hello back!"),
        ("user", "And again"),
    ]
    # The system message is never a stored turn.
    roles = [m["role"] for m in (await detail_of(client, conversation["id"]))["messages"]]
    assert roles == ["user", "assistant", "user", "assistant"]

    # Control: no snapshot, no system message.
    plain = await create_conversation(client)
    assert (await send(client, plain["id"], "Hello there")).status_code == 201
    assert fake_openai.last_body()["messages"] == [{"role": "user", "content": "Hello there"}]
    assert (await send(client, plain["id"], "Again")).status_code == 201
    assert [m["role"] for m in fake_openai.last_body()["messages"]] == [
        "user",
        "assistant",
        "user",
    ]


async def test_snapshot_is_immutable_and_survives_library_edits(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """Snapshot, not reference: editing or deleting the library row it came
    from changes nothing; no conversation route writes the pair (a rename
    body carrying it is ignored, the draft PUT and a send leave it alone)."""
    await seed_model(app)
    response = await client.post("/api/prompts", json=SYSTEM, headers=as_user("alice"))
    assert response.status_code == 201
    prompt_id = response.json()["id"]
    preset_id = await seed_prompt(app, name="Preset", body="Preset text.")
    conversation = await create_conversation(client, system_prompt=SYSTEM)
    from_preset = await create_conversation(
        client, system_prompt={"name": "Preset", "body": "Preset text."}
    )

    response = await client.put(
        f"/api/prompts/{prompt_id}",
        json={"name": "Renamed", "body": "Edited text."},
        headers=as_user("alice"),
    )
    assert response.status_code == 200
    response = await client.delete(f"/api/prompts/{prompt_id}", headers=as_user("alice") | JSON)
    assert response.status_code == 204
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("DELETE FROM prompts WHERE id = ?", (preset_id,))
        await db.commit()
    finally:
        await db.close()

    response = await client.put(
        f"/api/conversations/{conversation['id']}",
        json={"title": "Renamed chat", "system_prompt": {"name": "X", "body": "Y"}},
        headers=as_user("alice"),
    )
    assert response.status_code == 200
    assert response.json()["title"] == "Renamed chat"
    assert response.json()["system_prompt_name"] == "House style"
    response = await client.put(
        f"/api/conversations/{conversation['id']}/draft",
        json={"draft": "typing", "system_prompt": None},
        headers=as_user("alice"),
    )
    assert response.status_code == 200
    fake_openai.script_stream(["ok"])
    assert (await send(client, conversation["id"], "go")).status_code == 201
    assert fake_openai.last_body()["messages"][0] == {"role": "system", "content": SYSTEM["body"]}

    detail = await detail_of(client, conversation["id"])
    assert (detail["title"], detail["system_prompt_name"], detail["system_prompt"]) == (
        "Renamed chat",
        "House style",
        SYSTEM["body"],
    )
    detail = await detail_of(client, from_preset["id"])
    assert (detail["system_prompt_name"], detail["system_prompt"]) == ("Preset", "Preset text.")


async def test_fit_recheck_counts_the_system_prompt(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """The snapshot is prompt tokens on every turn, so the send-time fit
    re-check charges it: a message that fits without one is 422 with it —
    before any insert and with no chat request — and the detail's estimate
    includes its characters."""
    # room: 4452 - (4096 + 256) = 100 tokens (M5.2: the cap plus the clamp margin)
    await seed_model(app, context_length=4452)
    long_prompt = {"name": "Long", "body": "x" * 380}  # 95 tokens by chars // 4
    conversation = await create_conversation(client, system_prompt=long_prompt)
    plain = await create_conversation(client)
    message = "y" * 40  # 10 tokens; 105 with the prompt

    probes_before = len(fake_openai.requests)
    response = await send(client, conversation["id"], message)
    assert response.status_code == 422, response.text
    # The typed object the client renders (with its Compact action).
    assert response.json()["detail"] == {
        "error": "context_overflow",
        "estimate": 105,
        "room": 100,
        "context_length": 4452,
        "reserved": 4096 + 256,
    }
    probes = fake_openai.requests[probes_before:]
    assert [r.url.path.endswith("/v1/models") for r in probes] == [True]  # probe ran, no chat
    assert (await detail_of(client, conversation["id"]))["messages"] == []

    # Control: the same message without the snapshot fits.
    assert (await send(client, plain["id"], message)).status_code == 201



# --- reasoning levels --------------------------------------------------


async def _chat_bodies(fake: FakeOpenAI) -> list[dict]:
    return [
        json.loads(r.content.decode())
        for r in fake.requests
        if r.url.path.endswith("/v1/chat/completions")
    ]


async def test_send_on_a_switch_row(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """Null/omitted = the row's default (the switch preset starts off) and
    an explicit ``on`` picks the ON fragment; the resolved id rides both
    message rows on the wire and in the DB."""
    await seed_model(app, preset="switch_enable_thinking")
    conversation = await create_conversation(client)
    fake_openai.script_stream(["plain"])
    response = await send(client, conversation["id"], "first")
    assert response.status_code == 201, response.text
    assert fake_openai.last_body()["chat_template_kwargs"] == {"enable_thinking": False}
    result = response.json()
    assert result["user_message"]["reasoning_level"] == "off"
    assert result["assistant_message"]["reasoning_level"] == "off"
    assert result["assistant_message"]["reasoning_enabled"] is False

    fake_openai.script_stream([{"reasoning": "let me think"}, "thought out"])
    response = await send(client, conversation["id"], "second", reasoning_level="on")
    assert response.status_code == 201, response.text
    assert fake_openai.last_body()["chat_template_kwargs"] == {"enable_thinking": True}
    result = response.json()
    assert result["user_message"]["reasoning_level"] == "on"
    assert result["assistant_message"]["reasoning_level"] == "on"
    assert result["assistant_message"]["reasoning"] == "let me think"
    assert result["assistant_message"]["reasoning_enabled"] is True

    fake_openai.script_stream(["explicit off"])
    response = await send(client, conversation["id"], "third", reasoning_level="off")
    assert response.status_code == 201
    assert fake_openai.last_body()["chat_template_kwargs"] == {"enable_thinking": False}
    # An explicit null is the default too.
    fake_openai.script_stream(["null"])
    response = await send(client, conversation["id"], "fourth", reasoning_level=None)
    assert response.status_code == 201
    assert response.json()["user_message"]["reasoning_level"] == "off"

    detail = await detail_of(client, conversation["id"])
    levels = [m["reasoning_level"] for m in detail["messages"]]
    assert levels == ["off", "off", "on", "on", "off", "off", "off", "off"]


async def test_send_on_a_dial_row(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    await seed_model(app, preset="dial_reasoning_effort")
    conversation = await create_conversation(client)
    for level, expected in ((None, "medium"), ("high", "high"), ("low", "low")):
        fake_openai.script_stream(["ok"])
        response = await send(client, conversation["id"], f"at {level}", reasoning_level=level)
        assert response.status_code == 201, response.text
        body = fake_openai.last_body()
        assert body["reasoning_effort"] == expected  # the top-level field
        assert "chat_template_kwargs" not in body
        assert response.json()["assistant_message"]["reasoning_level"] == expected


async def test_send_on_none_rows_is_plain(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """Both none presets send no reasoning key at all; the level id still
    lands on the rows (``on`` for Always on, ``off`` for No reasoning), and
    ``reasoning_enabled`` says whether a trace arrived, not what the level
    was — deriving it from the level would write false beside a stored trace
    on every Always-on message."""
    await seed_model(app)  # always_on
    await seed_model(app, endpoint_id="ep-2", model="test-model", preset="no_reasoning")
    always_on = await create_conversation(client)
    fake_openai.script_stream([{"reasoning_content": "traced"}, "answer"])
    response = await send(client, always_on["id"], "hi")
    assert response.status_code == 201, response.text
    body = fake_openai.last_body()
    assert "chat_template_kwargs" not in body and "reasoning_effort" not in body
    assistant = response.json()["assistant_message"]
    assert (assistant["reasoning_level"], assistant["reasoning_enabled"]) == ("on", True)
    assert assistant["reasoning"] == "traced"

    no_reasoning = await create_conversation(client, endpoint_id="ep-2")
    fake_openai.script_stream(["answer"])
    response = await send(client, no_reasoning["id"], "hi")
    assert response.status_code == 201, response.text
    body = fake_openai.last_body()
    assert "chat_template_kwargs" not in body and "reasoning_effort" not in body
    assistant = response.json()["assistant_message"]
    assert (assistant["reasoning_level"], assistant["reasoning_enabled"]) == ("off", False)


async def test_send_with_a_level_the_row_lacks_is_422(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """Never a silent substitution: an explicit id outside the row's levels
    is refused naming them, before anything persists and with no chat
    request; a non-string is a 422 too. ``on`` on a none row is fine."""
    await seed_model(app, preset="switch_enable_thinking")
    conversation = await create_conversation(client)
    before = len(fake_openai.requests)
    for level in ("medium", "ON", "", "true"):
        response = await send(client, conversation["id"], "hi", reasoning_level=level)
        assert response.status_code == 422, (level, response.text)
        detail = response.json()["detail"]
        assert "off" in detail and "on" in detail, detail
    for level in (True, 1, ["on"]):
        response = await send(client, conversation["id"], "hi", reasoning_level=level)
        assert response.status_code == 422, level
    assert not await _chat_bodies(fake_openai)
    assert len(fake_openai.requests) - before <= 4  # the availability probes only
    assert (await detail_of(client, conversation["id"]))["messages"] == []
    assert (await detail_of(client, conversation["id"]))["title"] == "New conversation"


async def test_detail_reasoning_and_effective_level(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """The detail carries the row's config and the EFFECTIVE level: the
    stored ``composer_prefs.reasoning_level`` when the row has it, the
    default otherwise — flagged stale when a stored id was overridden (the
    row reclassified under it), never when the pref is null or absent. The
    prefs themselves are served as stored."""
    await seed_model(app, preset="switch_enable_thinking")
    conversation = await create_conversation(client)
    url = f"/api/conversations/{conversation['id']}"
    detail = await detail_of(client, conversation["id"])
    assert detail["reasoning"] == {"shape": "switch", "levels": ["off", "on"], "default": "off"}
    assert (detail["reasoning_level"], detail["reasoning_level_stale"]) == ("off", False)
    assert detail["composer_prefs"] is None

    async def put_prefs(stored: dict | None) -> httpx.Response:
        return await client.put(
            url + "/draft",
            json={"draft": "x", "composer_prefs": stored},
            headers=as_user("alice"),
        )

    prefs = {"reasoning_level": "on", "streaming": True}
    response = await put_prefs(prefs)
    assert response.status_code == 200, response.text
    assert response.json()["composer_prefs"] == prefs
    detail = await detail_of(client, conversation["id"])
    assert (detail["reasoning_level"], detail["reasoning_level_stale"]) == ("on", False)
    assert detail["composer_prefs"] == prefs

    # A null level, and prefs without the key: the default, not stale.
    for stored in ({**prefs, "reasoning_level": None}, {"streaming": True}):
        response = await put_prefs(stored)
        assert response.status_code == 200, response.text
        detail = await detail_of(client, conversation["id"])
        assert (detail["reasoning_level"], detail["reasoning_level_stale"]) == ("off", False)
    assert detail["composer_prefs"] == {"reasoning_level": None, "streaming": True}

    # The prefs shape is strict: unknown keys (the M1 boolean included),
    # non-string ids and over-long ids are 422.
    for bad in (
        {"reasoning": True, "streaming": True},
        {**prefs, "reasoning_level": True},
        {**prefs, "reasoning_level": "x" * (reasoning.LEVEL_ID_MAX_CHARS + 1)},
        {**prefs, "extra": 1},
    ):
        response = await put_prefs(bad)
        assert response.status_code == 422, bad
    # A level the row does not (yet) have is stored — the row can change —
    # and resolves to the default, flagged stale.
    response = await put_prefs({**prefs, "reasoning_level": "high"})
    assert response.status_code == 200
    detail = await detail_of(client, conversation["id"])
    assert (detail["reasoning_level"], detail["reasoning_level_stale"]) == ("off", True)

    # The wizard (or an admin) reclassifies the row to a dial under a stored
    # switch id: the default with the stale flag, the config the new one.
    assert (await put_prefs(prefs)).status_code == 200
    columns = reasoning.validate_struct(reasoning.preset_values("dial_reasoning_effort")).columns()
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(
            "UPDATE model_settings SET reasoning_shape = ?, reasoning_levels = ?,"
            " reasoning_default = ?, reasoning_fragments = ?, resend_reasoning = ?",
            tuple(columns[field] for field in reasoning.STRUCT_FIELDS),
        )
        await db.commit()
    finally:
        await db.close()
    detail = await detail_of(client, conversation["id"])
    assert detail["reasoning"] == {
        "shape": "dial",
        "levels": ["low", "medium", "high"],
        "default": "medium",
    }
    assert (detail["reasoning_level"], detail["reasoning_level_stale"]) == ("medium", True)
    assert detail["composer_prefs"]["reasoning_level"] == "on"  # stored, untouched
    # A send with no level goes out at the new default; the stale pref is
    # not consulted (the client sends what it shows).
    fake_openai.script_stream(["ok"])
    assert (await send(client, conversation["id"], "hi")).status_code == 201
    assert fake_openai.last_body()["reasoning_effort"] == "medium"

    # The row gone: no config, no level, not stale; the M2 vision rule holds.
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("DELETE FROM model_settings")
        await db.commit()
    finally:
        await db.close()
    detail = await detail_of(client, conversation["id"])
    assert detail["reasoning"] is None
    assert (detail["reasoning_level"], detail["reasoning_level_stale"]) == (None, False)
    assert detail["vision"] is False


async def test_models_carry_reasoning_config(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app, preset="dial_reasoning_effort_replay")
    await seed_model(app, endpoint_id="ep-2", model="test-model", preset="switch_enable_thinking")
    response = await client.get("/api/models", headers=as_user("alice"))
    assert response.status_code == 200
    by_endpoint = {m["endpoint_id"]: m["reasoning"] for m in response.json()}
    assert by_endpoint == {
        "ep-1": {"shape": "dial", "levels": ["low", "medium", "high"], "default": "medium"},
        "ep-2": {"shape": "switch", "levels": ["off", "on"], "default": "off"},
    }
    assert all(m["live"] for m in response.json())


# --- replayed reasoning (resend_reasoning) -------------------------------------


async def test_history_replays_traces_when_resend_reasoning(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """Under ``resend_reasoning`` every stored assistant trace rides as
    ``reasoning_content`` on its turn — exact shape, a traceless turn bare,
    user turns untouched; a row without the flag strips as before."""
    await seed_model(app, preset="dial_reasoning_effort_replay")
    await seed_model(app, endpoint_id="ep-2", model="test-model", preset="dial_reasoning_effort")
    replay = await create_conversation(client, system_prompt=SYSTEM)
    fake_openai.script_stream([{"reasoning_content": "chain one"}, "Answer one"])
    assert (await send(client, replay["id"], "q1")).status_code == 201
    fake_openai.script_stream(["Answer two"])  # no trace this turn
    assert (await send(client, replay["id"], "q2")).status_code == 201
    assert fake_openai.last_body()["messages"] == [
        {"role": "system", "content": SYSTEM["body"]},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "Answer one", "reasoning_content": "chain one"},
        {"role": "user", "content": "q2"},
    ]
    fake_openai.script_stream([{"reasoning": "chain three"}, "Answer three"])
    assert (await send(client, replay["id"], "q3")).status_code == 201
    fake_openai.script_stream(["Answer four"])
    assert (await send(client, replay["id"], "q4", reasoning_level="low")).status_code == 201
    sent = fake_openai.last_body()
    assert sent["reasoning_effort"] == "low"
    assert [(m["role"], m.get("reasoning_content")) for m in sent["messages"]] == [
        ("system", None),
        ("user", None),
        ("assistant", "chain one"),
        ("user", None),
        ("assistant", None),
        ("user", None),
        ("assistant", "chain three"),
        ("user", None),
    ]

    # Control: the same exchange on the row without the flag strips.
    plain = await create_conversation(client, endpoint_id="ep-2")
    fake_openai.script_stream([{"reasoning_content": "chain one"}, "Answer one"])
    assert (await send(client, plain["id"], "q1")).status_code == 201
    fake_openai.script_stream(["Answer two"])
    assert (await send(client, plain["id"], "q2")).status_code == 201
    assert fake_openai.last_body()["messages"] == [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "Answer one"},
        {"role": "user", "content": "q2"},
    ]
    assert "chain one" not in json.dumps(fake_openai.last_body())


async def test_fit_recheck_counts_replayed_reasoning(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """A replayed trace is prompt text upstream, so the send-time fit
    re-check charges it (``chars // 4``): the same history that fits on a
    stripping row is 422 on the replaying one, with the trace's characters
    in the estimate, before any insert and with no chat request."""
    await seed_model(app, preset="dial_reasoning_effort_replay", context_length=4452)  # room 100
    await seed_model(
        app,
        endpoint_id="ep-2",
        model="test-model",
        preset="dial_reasoning_effort",
        context_length=4452,
    )
    trace = "t" * 380  # 95 tokens on its own
    outcomes: dict[str, int] = {}
    for endpoint_id in ("ep-1", "ep-2"):
        conversation = await create_conversation(client, endpoint_id=endpoint_id)
        fake_openai.script_stream([{"reasoning_content": trace}, "ok"])
        assert (await send(client, conversation["id"], "abcd")).status_code == 201
        before = len(fake_openai.requests)
        fake_openai.script_stream(["fine"])
        response = await send(client, conversation["id"], "y" * 40)
        outcomes[endpoint_id] = response.status_code
        if response.status_code == 422:
            detail = response.json()["detail"]
            # M5.2 reckoning: the first reply's measured prompt_tokens — the
            # fake counts "abcd" // 4 = 1 — plus the estimate of the reply
            # with its replayed trace (2 + 380 chars → 95) and this message
            # (40 chars → 10): 1 + 95 + 10 = 106, the same 106 the whole-
            # payload estimate gave, by construction of the fake's counting.
            assert (detail["error"], detail["estimate"], detail["room"]) == (
                "context_overflow",
                106,
                100,
            )
            probes = fake_openai.requests[before:]
            assert [r.url.path.endswith("/v1/models") for r in probes] == [True]
            assert len((await detail_of(client, conversation["id"]))["messages"]) == 2
    assert outcomes == {"ep-1": 422, "ep-2": 201}
