"""Migration 020 against a live-shaped database at user_version 19: a project
with a chat, a folder, a file with two versions and an attachment on one of
them. Every row keeps its values and starts with no provenance (and every
message with no ``turn_end``); the columns carry the declared types, the
four partial indexes exist, a chat delete SET NULLs a version's
``conversation_id`` and leaves the plain ids, and every check comes back
clean."""

import shutil
from pathlib import Path

import aiosqlite

from bungalow.db import MIGRATIONS_DIR, connect, run_migrations

VERSION_COLUMNS = (
    "id, project_id, owner_uid, entry_id, number, blob_id, size, action, restored_from,"
    " hidden_at, reader, created_at"
)
ENTRY_COLUMNS = "id, project_id, owner_uid, parent_id, kind, name, name_key"
NEW_VERSION_COLUMNS = (
    "conversation_id",
    "turn_id",
    "message_id",
    "parent_version_id",
    "turn_base_version_id",
    "undone_at",
)
NEW_ENTRY_COLUMNS = ("created_turn_id", "created_parent_id", "created_name")


async def _seed_v19(db_file: Path, tmp_path: Path) -> tuple[list[tuple[object, ...]], ...]:
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("[0-9]*.sql")):
        if int(file.name[:3]) < 20:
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
        await db.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, project_id,"
            " project_number, created_at, updated_at)"
            " VALUES ('c', 'u', 'e', 'm', 'T', 'p', 1, 't', 't')"
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
            " VALUES ('m', 'c', 'user', 'hi', 't', 'm')"
        )
        await db.execute(
            "INSERT INTO file_blobs (id, owner_uid, sha256, size, created_at) VALUES"
            " ('b1', 'u', 'h1', 3, 't'), ('b2', 'u', 'h2', 4, 't')"
        )
        await db.execute(
            f"INSERT INTO project_entries ({ENTRY_COLUMNS}, created_at, updated_at) VALUES"
            " ('d', 'p', 'u', NULL, 'folder', 'docs', 'docs', 't', 't'),"
            " ('f', 'p', 'u', 'd', 'file', 'a.md', 'a.md', 't', 't')"
        )
        await db.execute(
            f"INSERT INTO project_file_versions ({VERSION_COLUMNS}) VALUES"
            " ('v1', 'p', 'u', 'f', 1, 'b1', 3, 'uploaded', NULL, NULL, 'text', 't1'),"
            " ('v2', 'p', 'u', 'f', 2, 'b2', 4, 'replaced', NULL, NULL, 'text', 't2')"
        )
        await db.execute(
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, token_estimate, created_at, version_id)"
            " VALUES ('a', 'm', 'u', 'text', 'docs/a.md', 'text/plain', 3, NULL, 1, 't', 'v1')"
        )
        await db.commit()
        cursor = await db.execute(
            f"SELECT {VERSION_COLUMNS} FROM project_file_versions ORDER BY id"
        )
        versions = [tuple(row) for row in await cursor.fetchall()]
        cursor = await db.execute(f"SELECT {ENTRY_COLUMNS} FROM project_entries ORDER BY id")
        entries = [tuple(row) for row in await cursor.fetchall()]
        return versions, entries
    finally:
        await db.close()


async def _migrated(
    tmp_path: Path,
) -> tuple[aiosqlite.Connection, list[tuple[object, ...]], list[tuple[object, ...]]]:
    db_file = tmp_path / "bungalow.db"
    versions, entries = await _seed_v19(db_file, tmp_path)
    await run_migrations(db_file)
    return await connect(db_file), versions, entries


async def test_migration_020_keeps_every_row_with_no_provenance(tmp_path: Path) -> None:
    db, versions, entries = await _migrated(tmp_path)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == 25
        new = ", ".join(NEW_VERSION_COLUMNS)
        cursor = await db.execute(
            f"SELECT {VERSION_COLUMNS}, {new} FROM project_file_versions ORDER BY id"
        )
        after = [tuple(row) for row in await cursor.fetchall()]
        width = len(NEW_VERSION_COLUMNS)
        assert [row[:-width] for row in after] == versions
        assert {row[-width:] for row in after} == {(None,) * width}
        new = ", ".join(NEW_ENTRY_COLUMNS)
        cursor = await db.execute(f"SELECT {ENTRY_COLUMNS}, {new} FROM project_entries ORDER BY id")
        after = [tuple(row) for row in await cursor.fetchall()]
        assert [row[:-3] for row in after] == entries
        assert {row[-3:] for row in after} == {(None, None, None)}
        cursor = await db.execute("SELECT id, turn_id, turn_end FROM messages")
        assert [tuple(row) for row in await cursor.fetchall()] == [("m", "m", None)]
        cursor = await db.execute("PRAGMA integrity_check")
        assert [row[0] for row in await cursor.fetchall()] == ["ok"]
        for table in ("project_file_versions", "project_entries", "attachments", "messages"):
            cursor = await db.execute(f"PRAGMA foreign_key_check({table})")
            assert await cursor.fetchall() == [], table
    finally:
        await db.close()


async def test_the_columns_and_indexes_on_a_fresh_database(tmp_path: Path) -> None:
    db_file = tmp_path / "fresh.db"
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA table_info(project_file_versions)")
        columns = {row["name"]: row for row in await cursor.fetchall()}
        for name in NEW_VERSION_COLUMNS:
            column = columns[name]
            assert (column["type"], column["notnull"], column["dflt_value"]) == ("TEXT", 0, None)
        cursor = await db.execute("PRAGMA foreign_key_list(project_file_versions)")
        keys = {row["from"]: row for row in await cursor.fetchall()}
        assert (keys["conversation_id"]["table"], keys["conversation_id"]["on_delete"]) == (
            "conversations",
            "SET NULL",
        )
        # Plain ids: no key a turn's delete or a version's delete could trip.
        for plain in ("turn_id", "message_id", "parent_version_id", "turn_base_version_id"):
            assert plain not in keys, plain
        cursor = await db.execute("PRAGMA table_info(project_entries)")
        columns = {row["name"]: row for row in await cursor.fetchall()}
        for name in NEW_ENTRY_COLUMNS:
            column = columns[name]
            assert (column["type"], column["notnull"], column["dflt_value"]) == ("TEXT", 0, None)
        cursor = await db.execute("PRAGMA foreign_key_list(project_entries)")
        assert not {row["from"] for row in await cursor.fetchall()} & set(NEW_ENTRY_COLUMNS)
        cursor = await db.execute("PRAGMA table_info(messages)")
        column = {row["name"]: row for row in await cursor.fetchall()}["turn_end"]
        assert (column["type"], column["notnull"], column["dflt_value"]) == ("TEXT", 0, None)
        cursor = await db.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'index'"
            " AND name IN ('idx_versions_conversation', 'idx_versions_turn',"
            " 'idx_versions_message', 'idx_entries_created_turn')"
        )
        indexes = {row["name"]: row for row in await cursor.fetchall()}
        assert set(indexes) == {
            "idx_versions_conversation",
            "idx_versions_turn",
            "idx_versions_message",
            "idx_entries_created_turn",
        }
        assert indexes["idx_entries_created_turn"]["tbl_name"] == "project_entries"
        for index in indexes.values():
            assert " WHERE " in index["sql"] and "IS NOT NULL" in index["sql"], index["name"]
    finally:
        await db.close()


async def test_a_chat_delete_clears_the_chat_and_keeps_the_plain_ids(tmp_path: Path) -> None:
    db, _, _ = await _migrated(tmp_path)
    try:
        await db.execute(
            "UPDATE project_file_versions SET conversation_id = 'c', turn_id = 'm',"
            " message_id = 'tool-row', parent_version_id = 'v1', turn_base_version_id = 'v1'"
            " WHERE id = 'v2'"
        )
        await db.execute(
            "UPDATE project_entries SET created_turn_id = 'm', created_parent_id = 'd',"
            " created_name = 'a.md' WHERE id = 'f'"
        )
        await db.commit()
        await db.execute("DELETE FROM attachments")
        await db.execute("DELETE FROM conversations WHERE id = 'c'")
        await db.commit()
        cursor = await db.execute(
            "SELECT conversation_id, turn_id, message_id, parent_version_id,"
            " turn_base_version_id FROM project_file_versions WHERE id = 'v2'"
        )
        assert tuple(await cursor.fetchone()) == (None, "m", "tool-row", "v1", "v1")
        # The turn's rows are gone and nothing followed: the ids stay plain.
        cursor = await db.execute("SELECT COUNT(*) FROM messages")
        assert (await cursor.fetchone())[0] == 0
        cursor = await db.execute(
            "SELECT created_turn_id, created_parent_id, created_name FROM project_entries"
            " WHERE id = 'f'"
        )
        assert tuple(await cursor.fetchone()) == ("m", "d", "a.md")
        cursor = await db.execute("PRAGMA foreign_key_check")
        assert await cursor.fetchall() == []
    finally:
        await db.close()
