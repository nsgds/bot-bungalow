"""Migration 007 against a database at user_version 6 with rows in every
table it touches: additive only — ``messages.prompt_tokens`` and the
conversation summary triple appear NULL on every existing row, nothing else
changes, and the new FK behaves as declared: deleting the seam message SET
NULLs ``summary_upto_message_id`` while the conversation row survives, and a
conversation delete still cascades its messages."""

import shutil
from pathlib import Path

import aiosqlite

from bungalow.db import MIGRATIONS_DIR, connect, run_migrations


async def _columns(db: aiosqlite.Connection, table: str) -> list[str]:
    cursor = await db.execute(f"PRAGMA table_info({table})")
    return [row["name"] for row in await cursor.fetchall()]


async def _seed_m35_database(db_file: Path, tmp_path: Path) -> None:
    """001–006 from a copy of the shipped files, then one row per table."""
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("00[1-6]_*.sql")):
        shutil.copy(file, older / file.name)
    await run_migrations(db_file, older)
    db = await connect(db_file)
    try:
        await db.execute(
            "INSERT INTO users (uid, username, is_seen_admin, last_seen) VALUES ('u', 'u', 0, 't')"
        )
        await db.execute(
            "INSERT INTO endpoints (id, name, base_url, created_at)"
            " VALUES ('e', 'E', 'http://x', 't')"
        )
        await db.execute(
            "INSERT INTO model_settings (id, endpoint_id, model, enabled, context_length)"
            " VALUES ('ms', 'e', 'm', 1, 8192)"
        )
        for cid in ("c1", "c2"):
            await db.execute(
                "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
                " updated_at) VALUES (?, 'u', 'e', 'm', 'T', 't', 't')",
                (cid,),
            )
            for i, role in enumerate(("user", "assistant", "user", "assistant")):
                await db.execute(
                    "INSERT INTO messages (id, conversation_id, role, content, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (f"{cid}-m{i}", cid, role, f"text {i}", f"2026-09-05T00:00:0{i}+00:00"),
                )
        await db.commit()
    finally:
        await db.close()


async def test_migration_007_is_additive_and_nullable(tmp_path: Path) -> None:
    db_file = tmp_path / "t.db"
    await _seed_m35_database(db_file, tmp_path)
    await run_migrations(db_file)  # 001–006 applied: 007 runs here, and every later one

    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert int((await cursor.fetchone())[0]) == 25
        message_columns = await _columns(db, "messages")
        assert "prompt_tokens" in message_columns
        conversation_columns = await _columns(db, "conversations")
        assert {"summary", "summary_upto_message_id", "summary_created_at"} <= set(
            conversation_columns
        )
        # Every pre-existing row reads NULL in the new columns; the rows
        # themselves are untouched.
        cursor = await db.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE prompt_tokens IS NOT NULL"
        )
        assert (await cursor.fetchone())["n"] == 0
        cursor = await db.execute(
            "SELECT COUNT(*) AS n FROM conversations WHERE summary IS NOT NULL"
            " OR summary_upto_message_id IS NOT NULL OR summary_created_at IS NOT NULL"
        )
        assert (await cursor.fetchone())["n"] == 0
        cursor = await db.execute("SELECT COUNT(*) AS n FROM messages")
        assert (await cursor.fetchone())["n"] == 8
        cursor = await db.execute("SELECT content FROM messages WHERE id = 'c1-m3'")
        assert (await cursor.fetchone())["content"] == "text 3"
        # Nothing else moved: the M3.5 struct, the wizard table, the snapshot.
        assert "reasoning_fragments" in await _columns(db, "model_settings")
        assert "proposed" in await _columns(db, "wizard_runs")
        assert "system_prompt" in conversation_columns
        cursor = await db.execute("PRAGMA foreign_key_check")
        assert await cursor.fetchall() == []
    finally:
        await db.close()


async def test_migration_007_seam_fk_sets_null_and_cascade_still_holds(tmp_path: Path) -> None:
    db_file = tmp_path / "t.db"
    await _seed_m35_database(db_file, tmp_path)
    await run_migrations(db_file)

    db = await connect(db_file)  # foreign_keys=ON, as the app runs
    try:
        await db.execute(
            "UPDATE conversations SET summary = 'S', summary_upto_message_id = 'c1-m1',"
            " summary_created_at = 't' WHERE id = 'c1'"
        )
        await db.execute(
            "UPDATE conversations SET summary = 'S2', summary_upto_message_id = 'c2-m1',"
            " summary_created_at = 't' WHERE id = 'c2'"
        )
        await db.commit()
        # A seam pointing outside the messages table is refused (real FK).
        try:
            await db.execute(
                "UPDATE conversations SET summary_upto_message_id = 'nope' WHERE id = 'c1'"
            )
            await db.commit()
            raise AssertionError("FK not enforced")
        except aiosqlite.IntegrityError:
            await db.rollback()

        # Deleting the seam message: the pointer goes NULL, the summary text
        # and the conversation stay (the route treats it as inactive).
        await db.execute("DELETE FROM messages WHERE id = 'c1-m1'")
        await db.commit()
        cursor = await db.execute(
            "SELECT summary, summary_upto_message_id, summary_created_at FROM conversations"
            " WHERE id = 'c1'"
        )
        assert tuple(await cursor.fetchone()) == ("S", None, "t")

        # A conversation delete still cascades its messages, seam included.
        await db.execute("DELETE FROM conversations WHERE id = 'c2'")
        await db.commit()
        cursor = await db.execute("SELECT COUNT(*) AS n FROM messages WHERE conversation_id = 'c2'")
        assert (await cursor.fetchone())["n"] == 0
        cursor = await db.execute("PRAGMA foreign_key_check")
        assert await cursor.fetchall() == []
    finally:
        await db.close()
