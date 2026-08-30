"""Isolation suite: user A can never see user B's anything.

Cross-user access to every conversation route is 404 (never 403 — a foreign
conversation is indistinguishable from a missing one), lists never leak, and
admin group membership grants no read path into another user's history.
DB-level guards (uid keying + FKs actually ON) stay at the top.
"""

import sqlite3
from pathlib import Path

import httpx
import pytest
from conftest import as_admin, as_user, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI

from bungalow.db import connect, run_migrations

JSON = {"Content-Type": "application/json"}


async def make_conversation(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model"},
        headers=headers,
    )
    assert response.status_code == 201
    return response.json()["id"]


# --- DB-level guards ---------------------------------------------------------


async def test_foreign_keys_enforced_per_connection(tmp_path: Path) -> None:
    db_file = tmp_path / "t.db"
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at)"
                " VALUES ('m1', 'no-such-conversation', 'user', 'x', '2026-01-01T00:00:00Z')"
            )
    finally:
        await db.close()


async def test_conversations_are_uid_keyed(tmp_path: Path) -> None:
    db_file = tmp_path / "t.db"
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            # user_uid references users(uid): a conversation cannot exist
            # without an owner row.
            await db.execute(
                "INSERT INTO conversations"
                " (id, user_uid, endpoint_id, model, title, created_at, updated_at)"
                " VALUES ('c1', 'ghost', 'e1', 'm', 't', '2026-01-01', '2026-01-01')"
            )
    finally:
        await db.close()


# --- cross-user HTTP isolation ----------------------------------------------


async def test_cross_user_access_is_404_on_every_route(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client, as_user("alice"))
    upstream_calls_before = len(fake_openai.requests)

    bob = as_user("bob")
    attempts = [
        await client.get(f"/api/conversations/{conversation_id}", headers=bob),
        await client.get(f"/api/conversations/{conversation_id}/availability", headers=bob),
        await client.put(
            f"/api/conversations/{conversation_id}", json={"title": "mine now"}, headers=bob
        ),
        await client.post(
            f"/api/conversations/{conversation_id}/messages",
            json={"content": "injected"},
            headers=bob,
        ),
        await client.delete(f"/api/conversations/{conversation_id}", headers=bob | JSON),
    ]
    for response in attempts:
        assert response.status_code == 404  # never 403, never 2xx

    # Nothing reached upstream, and nothing about the conversation changed.
    assert len(fake_openai.requests) == upstream_calls_before
    response = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    assert response.status_code == 200
    detail = response.json()
    assert detail["title"] == "New conversation"
    assert detail["messages"] == []


async def test_lists_never_leak(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    alice_ids = {
        await make_conversation(client, as_user("alice")),
        await make_conversation(client, as_user("alice")),
    }
    bob_ids = {await make_conversation(client, as_user("bob"))}

    response = await client.get("/api/conversations", headers=as_user("alice"))
    assert {c["id"] for c in response.json()} == alice_ids
    response = await client.get("/api/conversations", headers=as_user("bob"))
    assert {c["id"] for c in response.json()} == bob_ids
    response = await client.get("/api/conversations", headers=as_user("carol"))
    assert response.json() == []


async def test_admin_has_no_read_path_into_others_conversations(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client, as_user("alice"))

    root = as_admin("root")
    response = await client.get(f"/api/conversations/{conversation_id}", headers=root)
    assert response.status_code == 404
    response = await client.get(f"/api/conversations/{conversation_id}/availability", headers=root)
    assert response.status_code == 404
    response = await client.delete(f"/api/conversations/{conversation_id}", headers=root | JSON)
    assert response.status_code == 404

    response = await client.get("/api/conversations", headers=root)
    assert response.json() == []

    # Alice's conversation survived the admin's attempts untouched.
    response = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    assert response.status_code == 200
