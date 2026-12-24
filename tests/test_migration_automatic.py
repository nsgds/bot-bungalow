"""Migration 023 against a live-shaped database at user_version 22: two
users, a project with two chats (one never updated since its creation), a
Simple chat, a start row, a request and its chain, another user's project.
Every row keeps its values; each chat's seen_at starts at its updated_at
(nothing reads as unread at the deploy) while updated_at stays as it was;
the start rows' origin, the chains' budgets, counts, allowance and pause,
and the projects' automatic pause carry their declared types and defaults;
nothing of a "wait for me" switch or a draft stamp exists; and every check
comes back clean."""

import shutil
from pathlib import Path

import aiosqlite

from bungalow.db import MIGRATIONS_DIR, connect, run_migrations

CHAIN_ADDED = {
    "budget": ("INTEGER", 1, "10"),
    "used": ("INTEGER", 1, "0"),
    "requests": ("INTEGER", 1, "0"),
    "changes": ("INTEGER", 1, "0"),
    "changes_allowed": ("INTEGER", 1, "32"),
    "seconds": ("INTEGER", 1, "0"),
    "paused": ("TEXT", 0, None),
    "banner_hidden_at": ("TEXT", 0, None),
}
CONVERSATION_ROWS = "id, user_uid, title, project_id, project_number, created_at, updated_at"


async def _seed_v22(db_file: Path, tmp_path: Path) -> dict[str, list[tuple]]:
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("[0-9]*.sql")):
        if int(file.name[:3]) <= 22:
            shutil.copy(file, older / file.name)
    await run_migrations(db_file, older)
    db = await connect(db_file)
    try:
        await db.execute(
            "INSERT INTO users (uid, username, is_seen_admin, last_seen) VALUES"
            " ('u', 'u', 0, 't'), ('v', 'v', 0, 't')"
        )
        await db.execute(
            "INSERT INTO endpoints (id, name, base_url, created_at) VALUES ('e', 'E', 'x', 't')"
        )
        await db.execute(
            "INSERT INTO projects (id, owner_uid, name, next_chat_number, next_mail_number,"
            " created_at, updated_at) VALUES ('p', 'u', 'P', 3, 2, 't0', 't1'),"
            " ('q', 'v', 'Q', 1, 1, 't0', 't0')"
        )
        await db.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, project_id,"
            " project_number, created_at, updated_at) VALUES"
            " ('a', 'u', 'e', 'm', 'Planner', 'p', 1, '2026-09-01T10:00:00+00:00',"
            " '2026-09-20T08:30:00.123456+00:00'),"
            " ('b', 'u', 'e', 'm', 'Researcher', 'p', 2, '2026-09-02T10:00:00+00:00',"
            " '2026-09-02T10:00:00+00:00'),"
            " ('s', 'u', 'e', 'm', 'Simple', NULL, NULL, '2026-09-03T10:00:00+00:00',"
            " '2026-09-29T23:59:59+00:00'),"
            " ('z', 'v', 'e', 'm', 'Theirs', NULL, NULL, 't', 't')"
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
            " VALUES ('m', 'b', 'user', 'hi', 't', 'm'), ('r', 'b', 'assistant', 'yo', 't', 'm')"
        )
        await db.execute(
            "INSERT INTO mail_chains (id, project_id, owner_uid, started_in, first_words,"
            " created_at) VALUES ('c1', 'p', 'u', 'm', 'Plan the garden', 't')"
        )
        await db.execute(
            "INSERT INTO mail (id, project_id, owner_uid, number, kind, state, sender_id,"
            " sender_number, sender_title, recipient_id, recipient_number, recipient_title,"
            " text, delivered_in_message_id, chain_id, created_at) VALUES ('r1', 'p', 'u', 1,"
            " 'request', 'read', 'a', 1, 'Planner', 'b', 2, 'Researcher', 'x', 'm', 'c1', 't')"
        )
        await db.commit()
        out: dict[str, list[tuple]] = {}
        for table, columns in (
            ("conversations", CONVERSATION_ROWS),
            ("messages", "id, conversation_id, role, content, turn_id, chain_id"),
            ("mail", "id, kind, state, chain_id, delivered_in_message_id"),
            ("mail_chains", "id, project_id, owner_uid, started_in, first_words, created_at"),
            ("projects", "id, owner_uid, name, next_chat_number, next_mail_number, updated_at"),
        ):
            cursor = await db.execute(f"SELECT {columns} FROM {table} ORDER BY id")
            out[table] = [tuple(row) for row in await cursor.fetchall()]
        return out
    finally:
        await db.close()


async def _migrated(tmp_path: Path) -> tuple[aiosqlite.Connection, dict[str, list[tuple]]]:
    db_file = tmp_path / "bungalow.db"
    before = await _seed_v22(db_file, tmp_path)
    await run_migrations(db_file)
    return await connect(db_file), before


async def _columns(db: aiosqlite.Connection, table: str) -> dict[str, tuple[str, int, str | None]]:
    cursor = await db.execute(f"PRAGMA table_info({table})")
    return {
        row["name"]: (row["type"], row["notnull"], row["dflt_value"])
        for row in await cursor.fetchall()
    }


async def test_migration_023_keeps_every_row_and_adds_the_automatic_columns(
    tmp_path: Path,
) -> None:
    db, before = await _migrated(tmp_path)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == 25
        for table, rows in before.items():
            columns = {
                "conversations": CONVERSATION_ROWS,
                "messages": "id, conversation_id, role, content, turn_id, chain_id",
                "mail": "id, kind, state, chain_id, delivered_in_message_id",
                "mail_chains": "id, project_id, owner_uid, started_in, first_words, created_at",
                "projects": "id, owner_uid, name, next_chat_number, next_mail_number, updated_at",
            }[table]
            cursor = await db.execute(f"SELECT {columns} FROM {table} ORDER BY id")
            assert [tuple(row) for row in await cursor.fetchall()] == rows, table
        # Every chat, both users', reads as seen at its last update, which
        # the migration leaves as it was.
        cursor = await db.execute("SELECT id, seen_at, updated_at FROM conversations ORDER BY id")
        rows = [tuple(row) for row in await cursor.fetchall()]
        assert [(chat, seen) for chat, seen, _ in rows] == [
            ("a", "2026-09-20T08:30:00.123456+00:00"),
            ("b", "2026-09-02T10:00:00+00:00"),
            ("s", "2026-09-29T23:59:59+00:00"),
            ("z", "t"),
        ]
        assert all(seen == updated for _, seen, updated in rows)
        cursor = await db.execute("SELECT origin FROM messages")
        assert [row[0] for row in await cursor.fetchall()] == [None, None]
        cursor = await db.execute(
            "SELECT budget, used, requests, changes, changes_allowed, seconds, paused,"
            " banner_hidden_at FROM mail_chains"
        )
        assert tuple(await cursor.fetchone()) == (10, 0, 0, 0, 32, 0, None, None)
        cursor = await db.execute("SELECT id, auto_paused FROM projects ORDER BY id")
        assert [tuple(row) for row in await cursor.fetchall()] == [("p", None), ("q", None)]

        conversations = await _columns(db, "conversations")
        assert conversations["seen_at"] == ("TEXT", 0, None)
        assert not {"waits_for_user", "draft_at"} & set(conversations)
        assert (await _columns(db, "messages"))["origin"] == ("TEXT", 0, None)
        chains = await _columns(db, "mail_chains")
        assert {name: chains[name] for name in CHAIN_ADDED} == CHAIN_ADDED
        assert (await _columns(db, "projects"))["auto_paused"] == ("TEXT", 0, None)
        cursor = await db.execute("PRAGMA integrity_check")
        assert (await cursor.fetchone())[0] == "ok"
        cursor = await db.execute("PRAGMA foreign_key_check")
        assert await cursor.fetchall() == []
    finally:
        await db.close()


async def test_a_chain_made_after_it_takes_the_defaults(tmp_path: Path) -> None:
    db, _ = await _migrated(tmp_path)
    try:
        await db.execute(
            "INSERT INTO mail_chains (id, project_id, owner_uid, first_words, created_at)"
            " VALUES ('c2', 'p', 'u', 'Next', 't')"
        )
        await db.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, project_id,"
            " project_number, created_at, updated_at) VALUES ('n', 'u', 'e', 'm', 'New', 'p', 3,"
            " 't', 't')"
        )
        await db.commit()
        cursor = await db.execute(
            "SELECT budget, used, changes_allowed, paused FROM mail_chains WHERE id = 'c2'"
        )
        assert tuple(await cursor.fetchone()) == (10, 0, 32, None)
        # A chat made after the migration has no seen_at until it is seen.
        cursor = await db.execute("SELECT seen_at FROM conversations WHERE id = 'n'")
        assert (await cursor.fetchone())[0] is None
    finally:
        await db.close()
