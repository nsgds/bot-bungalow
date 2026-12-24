"""Migration 025 against a live-shaped database at user_version 24: a chat
with a finished turn and a turn the change limit ended. Every message keeps
its values and starts with no ``finish_reason`` (no backfill); the column is
a nullable TEXT with no default; ``turn_end`` is untouched; and every check
comes back clean."""

import shutil
from pathlib import Path

from bungalow.db import MIGRATIONS_DIR, connect, run_migrations

MESSAGE_ROWS = "id, conversation_id, role, content, created_at, turn_id, tool_calls, turn_end"


async def _seed_v24(db_file: Path, tmp_path: Path) -> list[tuple]:
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("[0-9]*.sql")):
        if int(file.name[:3]) <= 24:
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
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
            " updated_at) VALUES ('c', 'u', 'e', 'm', 'T', 't', 't')"
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id,"
            " tool_calls, turn_end) VALUES"
            " ('m1', 'c', 'user', 'hi', 't1', 'm1', NULL, NULL),"
            " ('m2', 'c', 'assistant', 'hello', 't2', 'm1', NULL, NULL),"
            " ('m3', 'c', 'user', 'edit', 't3', 'm3', NULL, NULL),"
            " ('m4', 'c', 'assistant', '', 't4', 'm3', '[]', 'changes_limit')"
        )
        await db.commit()
        cursor = await db.execute("PRAGMA table_info(messages)")
        assert "finish_reason" not in {row["name"] for row in await cursor.fetchall()}
        cursor = await db.execute(f"SELECT {MESSAGE_ROWS} FROM messages ORDER BY id")
        return [tuple(row) for row in await cursor.fetchall()]
    finally:
        await db.close()


async def test_migration_025_adds_an_empty_finish_reason(tmp_path: Path) -> None:
    db_file = tmp_path / "bungalow.db"
    before = await _seed_v24(db_file, tmp_path)
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == 33
        cursor = await db.execute(f"SELECT {MESSAGE_ROWS} FROM messages ORDER BY id")
        assert [tuple(row) for row in await cursor.fetchall()] == before
        cursor = await db.execute("PRAGMA table_info(messages)")
        columns = {
            row["name"]: (row["type"], row["notnull"], row["dflt_value"])
            for row in await cursor.fetchall()
        }
        assert columns["finish_reason"] == ("TEXT", 0, None)
        cursor = await db.execute("SELECT COUNT(*) FROM messages WHERE finish_reason IS NOT NULL")
        assert (await cursor.fetchone())[0] == 0
        await db.execute("UPDATE messages SET finish_reason = 'length' WHERE id = 'm2'")
        await db.commit()
        cursor = await db.execute("PRAGMA integrity_check")
        assert (await cursor.fetchone())[0] == "ok"
        cursor = await db.execute("PRAGMA foreign_key_check")
        assert await cursor.fetchall() == []
    finally:
        await db.close()
