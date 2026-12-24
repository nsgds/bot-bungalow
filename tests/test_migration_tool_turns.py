"""Migration 018 against a database at user_version 17: every message row
keeps its content and gains its turn — a user row its own id, a reply its
user row's, ties on ``created_at`` ordered by rowid, rows before any user
row NULL — the backfill's lookup is a range search, the new columns and the
index exist, ``model_settings.tools`` starts at 0, and with foreign keys on
afterwards deleting a turn's starting row takes the whole turn."""

import shutil
import sqlite3
from pathlib import Path

import aiosqlite
import pytest

from bungalow.db import MIGRATIONS_DIR, _split_statements, connect, run_migrations

T1, T2, T3 = "2026-01-01T00:00:01", "2026-01-01T00:00:02", "2026-01-01T00:00:03"

# (id, conversation, role, created_at) in insertion (rowid) order.
ROWS = [
    # Rows before any user row (the known orphans) stay outside every turn.
    ("orphan", "c1", "assistant", T1),
    ("u1", "c1", "user", T1),
    ("a1", "c1", "assistant", T1),  # the same instant as its user row, a later rowid
    ("u2", "c1", "user", T2),
    ("a2", "c1", "assistant", T3),
    ("extra", "c1", "assistant", T3),  # a second reply stays in its user's turn
    ("u3", "c2", "user", T2),
    ("a3", "c2", "assistant", T2),
]
EXPECTED = {
    "orphan": None,
    "u1": "u1",
    "a1": "u1",
    "u2": "u2",
    "a2": "u2",
    "extra": "u2",
    "u3": "u3",
    "a3": "u3",
}
NEW_COLUMNS = {
    "turn_id": "TEXT",
    "tool_calls": "TEXT",
    "tool_call_id": "TEXT",
    "tool_name": "TEXT",
    "tool_status": "TEXT",
    "tool_summary": "TEXT",
    "tools_hash": "TEXT",
    "tools_est": "INTEGER",
}


async def _seed_v17(db_file: Path, tmp_path: Path) -> None:
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("[0-9]*.sql")):
        if int(file.name[:3]) < 18:
            shutil.copy(file, older / file.name)
    await run_migrations(db_file, older)
    db = await connect(db_file)
    try:
        await db.execute(
            "INSERT INTO users (uid, username, is_seen_admin, last_seen) VALUES ('u', 'u', 0, 't')"
        )
        await db.execute(
            "INSERT INTO endpoints (id, name, base_url, created_at) VALUES ('e', 'E', 'x', 't')"
        )
        await db.execute(
            "INSERT INTO model_settings (id, endpoint_id, model, enabled, context_length, vision)"
            " VALUES ('ms', 'e', 'm', 1, 8192, 1)"
        )
        for chat in ("c1", "c2"):
            await db.execute(
                "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
                " updated_at) VALUES (?, 'u', 'e', 'm', 'T', 't', 't')",
                (chat,),
            )
        for message_id, chat, role, created_at in ROWS:
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (message_id, chat, role, f"text of {message_id}", created_at),
            )
        await db.execute(
            "UPDATE conversations SET summary = 's', summary_upto_message_id = 'a1',"
            " summary_created_at = 't' WHERE id = 'c1'"
        )
        await db.commit()
    finally:
        await db.close()


async def _migrated(tmp_path: Path) -> aiosqlite.Connection:
    db_file = tmp_path / "bungalow.db"
    await _seed_v17(db_file, tmp_path)
    await run_migrations(db_file)
    return await connect(db_file)


async def test_migration_018_places_every_row_in_its_turn(tmp_path: Path) -> None:
    db = await _migrated(tmp_path)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == 25
        cursor = await db.execute("SELECT id, content, turn_id FROM messages ORDER BY rowid")
        rows = [tuple(row) for row in await cursor.fetchall()]
        assert [row[0] for row in rows] == [row[0] for row in ROWS]
        assert all(content == f"text of {message_id}" for message_id, content, _ in rows)
        assert {message_id: turn for message_id, _, turn in rows} == EXPECTED
        cursor = await db.execute(
            "SELECT COUNT(*) FROM messages WHERE tool_calls IS NOT NULL OR tool_call_id IS NOT NULL"
            " OR tool_name IS NOT NULL OR tool_status IS NOT NULL OR tool_summary IS NOT NULL"
            " OR tools_hash IS NOT NULL OR tools_est IS NOT NULL"
        )
        assert (await cursor.fetchone())[0] == 0
        cursor = await db.execute("SELECT tools FROM model_settings")
        assert [row[0] for row in await cursor.fetchall()] == [0]
        cursor = await db.execute("PRAGMA integrity_check")
        assert [row[0] for row in await cursor.fetchall()] == ["ok"]
        for table in ("messages", "conversations", "attachments", "model_settings"):
            cursor = await db.execute(f"PRAGMA foreign_key_check({table})")
            assert await cursor.fetchall() == [], table
    finally:
        await db.close()


async def test_the_columns_and_the_index_exist_on_a_fresh_database(tmp_path: Path) -> None:
    db_file = tmp_path / "fresh.db"
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA table_info(messages)")
        columns = {row["name"]: row for row in await cursor.fetchall()}
        for name, kind in NEW_COLUMNS.items():
            assert columns[name]["type"] == kind, name
            assert columns[name]["notnull"] == 0 and columns[name]["dflt_value"] is None, name
        cursor = await db.execute("PRAGMA foreign_key_list(messages)")
        turn_fk = [row for row in await cursor.fetchall() if row["from"] == "turn_id"]
        assert [(row["table"], row["to"], row["on_delete"]) for row in turn_fk] == [
            ("messages", "id", "CASCADE")
        ]
        cursor = await db.execute("PRAGMA table_info(model_settings)")
        tools = next(row for row in await cursor.fetchall() if row["name"] == "tools")
        assert (tools["type"], tools["notnull"], tools["dflt_value"]) == ("INTEGER", 1, "0")
        cursor = await db.execute("PRAGMA index_list(messages)")
        assert "idx_messages_turn" in {row["name"] for row in await cursor.fetchall()}
        cursor = await db.execute(
            "EXPLAIN QUERY PLAN DELETE FROM messages WHERE turn_id = ?", ("x",)
        )
        plan = " ".join(row["detail"] for row in await cursor.fetchall())
        assert "idx_messages_turn" in plan, plan
    finally:
        await db.close()


async def test_the_backfill_searches_a_created_at_range(tmp_path: Path) -> None:
    db = await _migrated(tmp_path)
    try:
        backfill = next(
            statement
            for statement in _split_statements(
                (MIGRATIONS_DIR / "018_tool_turns.sql").read_text(), source="018"
            )
            if "UPDATE messages SET turn_id" in statement
        )
        cursor = await db.execute(f"EXPLAIN QUERY PLAN {backfill.rstrip(';')}")
        plan = " ".join(row["detail"] for row in await cursor.fetchall())
        assert "idx_messages_conversation (conversation_id=? AND created_at<?)" in plan, plan
    finally:
        await db.close()


async def test_deleting_a_turns_first_row_takes_the_turn(tmp_path: Path) -> None:
    db = await _migrated(tmp_path)
    try:
        # A new row starting its own turn is accepted with foreign keys on.
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
            " VALUES ('u4', 'c2', 'user', 'q', ?, 'u4')",
            (T3,),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id,"
            " tool_calls) VALUES ('s4', 'c2', 'assistant', '', ?, 'u4', '[]')",
            (T3,),
        )
        await db.commit()
        await db.execute("DELETE FROM messages WHERE id = 'u2'")
        await db.execute("DELETE FROM messages WHERE id = 'u4'")
        await db.commit()
        cursor = await db.execute("SELECT id FROM messages ORDER BY rowid")
        assert [row[0] for row in await cursor.fetchall()] == ["orphan", "u1", "a1", "u3", "a3"]
        # A turn_id naming no row is refused.
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
                " VALUES ('x', 'c2', 'tool', 'r', ?, 'nowhere')",
                (T3,),
            )
    finally:
        await db.close()
