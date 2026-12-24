"""Migration 017 against a live-shaped database at user_version 16: projects,
project and Simple chats, byte-owning attachments with a PDF and its pages,
and a row referencing a project file version. Every row is kept, the new
``copy_dim`` column is NULL on all of them, the conversations index exists
and serves the summary-seam lookup, and every check comes back clean."""

import shutil
from pathlib import Path

import aiosqlite

from bungalow.db import MIGRATIONS_DIR, connect, run_migrations

COLUMNS = (
    "id, message_id, user_uid, kind, filename, mime, size, stored_path, token_estimate,"
    " created_at, source_id, page, version_id"
)


async def _seed_v16(db_file: Path, tmp_path: Path) -> list[tuple[object, ...]]:
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("[0-9]*.sql")):
        if int(file.name[:3]) < 17:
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
            "INSERT INTO projects (id, owner_uid, name, created_at, updated_at)"
            " VALUES ('p', 'u', 'P', 't', 't')"
        )
        for chat, project in (("c-p", "p"), ("c-s", None)):
            await db.execute(
                "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, project_id,"
                " project_number, created_at, updated_at) VALUES (?, 'u', 'e', 'm', 'T', ?, ?,"
                " 't', 't')",
                (chat, project, 1 if project else None),
            )
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at)"
                " VALUES (?, ?, 'user', 'hi', 't')",
                (f"m-{chat}", chat),
            )
        await db.execute(
            "UPDATE conversations SET summary = 's', summary_upto_message_id = 'm-c-s',"
            " summary_created_at = 't' WHERE id = 'c-s'"
        )
        await db.execute(
            "INSERT INTO file_blobs (id, owner_uid, sha256, size, created_at)"
            " VALUES ('b', 'u', 'h', 5, 't')"
        )
        await db.execute(
            "INSERT INTO project_entries (id, project_id, owner_uid, parent_id, kind, name,"
            " name_key, created_at, updated_at) VALUES ('f', 'p', 'u', NULL, 'file', 'n.md',"
            " 'n.md', 't', 't')"
        )
        await db.execute(
            "INSERT INTO project_file_versions (id, project_id, owner_uid, entry_id, number,"
            " blob_id, size, action, reader, created_at) VALUES ('v', 'p', 'u', 'f', 1, 'b', 5,"
            " 'uploaded', 'text', 't')"
        )
        await db.execute(
            f"INSERT INTO attachments ({COLUMNS}) VALUES"
            " ('img', 'm-c-s', 'u', 'image', 'cat.png', 'image/png', 4, 'attachments/u/i.png',"
            "  1024, 't1', NULL, NULL, NULL),"
            " ('doc', 'm-c-p', 'u', 'document', 'r.pdf', 'application/pdf', 9,"
            "  'attachments/u/d.pdf', 2048, 't2', NULL, NULL, NULL),"
            " ('pg1', 'm-c-p', 'u', 'image', 'r p1.png', 'image/png', 5, 'attachments/u/1.png',"
            "  1024, 't2', 'doc', 1, NULL),"
            " ('pg2', 'm-c-p', 'u', 'image', 'r p2.jpg', 'image/jpeg', 6, 'attachments/u/2.jpg',"
            "  1024, 't2', 'doc', 2, NULL),"
            " ('ver', 'm-c-p', 'u', 'text', 'n.md', 'text/plain', 5, NULL, 2, 't3', NULL, NULL,"
            "  'v'),"
            " ('loose', NULL, 'u', 'text', 'x.txt', 'text/plain', 3, 'attachments/u/x.txt',"
            "  1, 't4', NULL, NULL, NULL)"
        )
        await db.commit()
        cursor = await db.execute(f"SELECT {COLUMNS} FROM attachments ORDER BY id")
        return [tuple(row) for row in await cursor.fetchall()]
    finally:
        await db.close()


async def _migrated(tmp_path: Path) -> tuple[aiosqlite.Connection, list[tuple[object, ...]]]:
    db_file = tmp_path / "bungalow.db"
    before = await _seed_v16(db_file, tmp_path)
    await run_migrations(db_file)
    return await connect(db_file), before


async def test_migration_017_keeps_every_row_and_adds_an_empty_copy_dim(tmp_path: Path) -> None:
    db, before = await _migrated(tmp_path)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == 33
        cursor = await db.execute(f"SELECT {COLUMNS} FROM attachments ORDER BY id")
        assert [tuple(row) for row in await cursor.fetchall()] == before
        cursor = await db.execute("SELECT COUNT(*), COUNT(copy_dim) FROM attachments")
        assert tuple(await cursor.fetchone()) == (6, 0)
        cursor = await db.execute("SELECT id, summary_upto_message_id FROM conversations")
        assert sorted(tuple(row) for row in await cursor.fetchall()) == [
            ("c-p", None),
            ("c-s", "m-c-s"),
        ]
        cursor = await db.execute("PRAGMA integrity_check")
        assert [row[0] for row in await cursor.fetchall()] == ["ok"]
        for table in ("attachments", "conversations", "messages", "project_file_versions"):
            cursor = await db.execute(f"PRAGMA foreign_key_check({table})")
            assert await cursor.fetchall() == [], table
    finally:
        await db.close()


async def test_migration_017_indexes_the_summary_seam(tmp_path: Path) -> None:
    db, _ = await _migrated(tmp_path)
    try:
        cursor = await db.execute("PRAGMA index_list(conversations)")
        assert "idx_conversations_summary_upto" in {row["name"] for row in await cursor.fetchall()}
        cursor = await db.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM conversations WHERE summary_upto_message_id = ?",
            ("m-c-s",),
        )
        plan = " ".join(row["detail"] for row in await cursor.fetchall())
        assert "idx_conversations_summary_upto" in plan, plan
        # Deleting the seam message still nulls the summary's pointer through it.
        await db.execute("DELETE FROM messages WHERE id = 'm-c-s'")
        await db.commit()
        cursor = await db.execute(
            "SELECT summary_upto_message_id FROM conversations WHERE id = 'c-s'"
        )
        assert (await cursor.fetchone())[0] is None
    finally:
        await db.close()


async def test_a_fresh_database_carries_the_column_and_the_index(tmp_path: Path) -> None:
    db_file = tmp_path / "fresh.db"
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA table_info(attachments)")
        columns = {row["name"]: row for row in await cursor.fetchall()}
        assert columns["copy_dim"]["type"] == "INTEGER"
        assert columns["copy_dim"]["notnull"] == 0 and columns["copy_dim"]["dflt_value"] is None
        cursor = await db.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'idx_conversations_summary_upto'"
        )
        assert "summary_upto_message_id" in (await cursor.fetchone())[0]
    finally:
        await db.close()
