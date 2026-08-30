"""Conversation CRUD + title rule + non-streaming send (happy path and
rollback-to-draft), all through the HTTP surface with the fake upstream.

Schema guards stay at the top: the migrated schema matches the M1.5 contract
(and nothing from M2+ ships early) and the app boots on a fresh data dir.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from conftest import as_user, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI

from bungalow.db import connect, db_path, run_migrations

JSON = {"Content-Type": "application/json"}


class ChatFlakyFake(FakeOpenAI):
    """FakeOpenAI with chat-only failure modes /v1/models cannot see:
    ``chat_down`` (endpoint dies between the availability probe and the send),
    ``chat_timeout`` (the configured upstream timeout expires — the hung-engine
    case), ``fail_echo`` (a 400 whose JSON body echoes the prompt back —
    escaped, the way real error bodies quote it), and ``fail_echo_headers`` (a
    gateway-style 400 error page that echoes the request headers,
    Authorization included)."""

    def __init__(self, models: list[str] | None = None) -> None:
        super().__init__(models)
        self.chat_down: bool = False
        self.chat_timeout: bool = False
        self.fail_echo: bool = False
        self.fail_echo_headers: bool = False

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/chat/completions"):
            if self.chat_down:
                self.requests.append(request)
                raise httpx.ConnectError("chat is down", request=request)
            if self.chat_timeout:
                self.requests.append(request)
                raise httpx.ReadTimeout("upstream timeout", request=request)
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
    client: httpx.AsyncClient, uid: str = "alice", endpoint_id: str = "ep-1"
) -> dict:
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": endpoint_id, "model": "test-model"},
        headers=as_user(uid),
    )
    assert response.status_code == 201
    return response.json()


# --- schema guards -----------------------------------------------------------


async def _columns(db_file: Path, table: str) -> set[str]:
    db = await connect(db_file)
    try:
        cursor = await db.execute(f"PRAGMA table_info({table})")
        return {row["name"] for row in await cursor.fetchall()}
    finally:
        await db.close()


async def test_migrations_create_m15_schema(tmp_path: Path) -> None:
    db_file = tmp_path / "t.db"
    await run_migrations(db_file)

    db = await connect(db_file)
    try:
        cursor = await db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row["name"] for row in await cursor.fetchall()}
        cursor = await db.execute("PRAGMA user_version")
        version = int((await cursor.fetchone())[0])
    finally:
        await db.close()
    assert {"users", "endpoints", "model_settings", "conversations", "messages"} <= tables
    # A fresh DB lands at the M1.5 migration.
    assert version == 3
    # M1.5 subset guard: M2+ tables must not ship early.
    assert not {"prompts", "user_settings", "attachments"} & tables

    # M1.5 subset guard on columns: no system_prompt/summary (M3/M4) on
    # conversations, no prompt_tokens (M4 usage capture) on messages.
    conv_cols = await _columns(db_file, "conversations")
    assert {
        "id",
        "user_uid",
        "endpoint_id",
        "model",
        "title",
        "draft",
        "composer_prefs",
        "created_at",
        "updated_at",
    } == conv_cols
    msg_cols = await _columns(db_file, "messages")
    assert msg_cols == {
        "id",
        "conversation_id",
        "role",
        "content",
        "reasoning",
        "reasoning_enabled",
        "streamed",
        "long_response",
        "created_at",
    }
    endpoint_cols = await _columns(db_file, "endpoints")
    assert endpoint_cols == {
        "id",
        "name",
        "base_url",
        "api_key",
        "output_cap_param",
        "send_include_usage",
        "reasoning_on_json",
        "reasoning_off_json",
        "created_at",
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
        "extended_max_output_tokens",
        "display_name",
        "reasoning_on_json",
        "reasoning_off_json",
    }


async def test_m1_migration_defaults(tmp_path: Path) -> None:
    """The M1 ALTERs must not disturb existing rows' semantics: fragments
    default to the inert '{}' on endpoints and to NULL (= inherit) on
    model_settings; toggle snapshots default to 0."""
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
        await db.commit()
        cursor = await db.execute("SELECT reasoning_on_json, reasoning_off_json FROM endpoints")
        row = await cursor.fetchone()
        assert (row["reasoning_on_json"], row["reasoning_off_json"]) == ("{}", "{}")
        cursor = await db.execute(
            "SELECT reasoning_on_json, reasoning_off_json FROM model_settings"
        )
        row = await cursor.fetchone()
        assert (row["reasoning_on_json"], row["reasoning_off_json"]) == (None, None)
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


# --- send --------------------------------------------------------------------


async def test_send_happy_path(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    await seed_model(app)
    conversation = await create_conversation(client)
    # Always-stream (M1.5): even a stream=false send hits the fake streamed.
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


async def test_send_timeout_names_the_timeout_in_502_detail(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: ChatFlakyFake
) -> None:
    """PLAN: a timeout rolls back like any upstream failure AND the notice
    names the timeout — a hung engine must not present like an instant
    connection refusal (same error code, distinct detail)."""
    await seed_model(app)
    conversation = await create_conversation(client)
    fake_openai.chat_timeout = True

    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages",
        json={"content": "Never answered"},
        headers=as_user("alice"),
    )
    assert response.status_code == 502
    body = response.json()
    assert body["error"] == "upstream_unreachable"  # availability mapping unchanged
    assert body["status"] is None
    assert body["detail"] == "timed out waiting for the model"
    assert body["draft"] == "Never answered"

    response = await client.get(
        f"/api/conversations/{conversation['id']}", headers=as_user("alice")
    )
    assert response.json()["messages"] == []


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
