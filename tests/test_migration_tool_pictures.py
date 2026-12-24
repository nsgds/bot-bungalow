"""Migration 019 against a live-shaped database at user_version 18: model rows
(one with tools on) and attachments of every shape — a person's upload, a
PDF with its pages, a row referencing a project file version and an unsent
upload. Every row keeps its values; ``tool_pictures`` starts at 0,
``picture_tokens`` and ``origin`` at NULL; the columns carry the declared
types and defaults, and every check comes back clean."""

import shutil
from pathlib import Path

import aiosqlite

from bungalow.db import MIGRATIONS_DIR, connect, run_migrations

ATTACHMENT_COLUMNS = (
    "id, message_id, user_uid, kind, filename, mime, size, stored_path, token_estimate,"
    " created_at, source_id, page, version_id, copy_dim"
)
MODEL_COLUMNS = "id, endpoint_id, model, enabled, context_length, vision, tools"


async def _seed_v18(db_file: Path, tmp_path: Path) -> tuple[list[tuple[object, ...]], ...]:
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("[0-9]*.sql")):
        if int(file.name[:3]) < 19:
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
            f"INSERT INTO model_settings ({MODEL_COLUMNS}) VALUES"
            " ('ms1', 'e', 'seeing', 1, 32768, 1, 1),"
            " ('ms2', 'e', 'blind', 0, 8192, 0, 0)"
        )
        await db.execute(
            "INSERT INTO projects (id, owner_uid, name, created_at, updated_at)"
            " VALUES ('p', 'u', 'P', 't', 't')"
        )
        await db.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, project_id,"
            " project_number, created_at, updated_at)"
            " VALUES ('c', 'u', 'e', 'seeing', 'T', 'p', 1, 't', 't')"
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
            " VALUES ('m', 'c', 'user', 'hi', 't', 'm')"
        )
        await db.execute(
            "INSERT INTO file_blobs (id, owner_uid, sha256, size, created_at)"
            " VALUES ('b', 'u', 'h', 5, 't')"
        )
        await db.execute(
            "INSERT INTO project_entries (id, project_id, owner_uid, parent_id, kind, name,"
            " name_key, created_at, updated_at) VALUES ('f', 'p', 'u', NULL, 'file', 'a.png',"
            " 'a.png', 't', 't')"
        )
        await db.execute(
            "INSERT INTO project_file_versions (id, project_id, owner_uid, entry_id, number,"
            " blob_id, size, action, reader, created_at) VALUES ('v', 'p', 'u', 'f', 1, 'b', 5,"
            " 'uploaded', 'image', 't')"
        )
        await db.execute(
            f"INSERT INTO attachments ({ATTACHMENT_COLUMNS}) VALUES"
            " ('img', 'm', 'u', 'image', 'cat.png', 'image/png', 4, 'attachments/u/i.png',"
            "  1024, 't1', NULL, NULL, NULL, NULL),"
            " ('doc', 'm', 'u', 'document', 'r.pdf', 'application/pdf', 9,"
            "  'attachments/u/d.pdf', 2048, 't2', NULL, NULL, NULL, NULL),"
            " ('pg1', 'm', 'u', 'image', 'r p1.png', 'image/png', 5, 'attachments/u/1.png',"
            "  1024, 't2', 'doc', 1, NULL, NULL),"
            " ('ver', 'm', 'u', 'image', 'a.png', 'image/png', 5, NULL, 1024, 't3', NULL, NULL,"
            "  'v', 2048),"
            " ('loose', NULL, 'u', 'text', 'x.txt', 'text/plain', 3, 'attachments/u/x.txt',"
            "  1, 't4', NULL, NULL, NULL, NULL)"
        )
        await db.commit()
        cursor = await db.execute(f"SELECT {MODEL_COLUMNS} FROM model_settings ORDER BY id")
        models = [tuple(row) for row in await cursor.fetchall()]
        cursor = await db.execute(f"SELECT {ATTACHMENT_COLUMNS} FROM attachments ORDER BY id")
        rows = [tuple(row) for row in await cursor.fetchall()]
        return models, rows
    finally:
        await db.close()


async def _migrated(
    tmp_path: Path,
) -> tuple[aiosqlite.Connection, list[tuple[object, ...]], list[tuple[object, ...]]]:
    db_file = tmp_path / "bungalow.db"
    models, rows = await _seed_v18(db_file, tmp_path)
    await run_migrations(db_file)
    return await connect(db_file), models, rows


async def test_migration_019_keeps_every_row_and_starts_without_pictures(tmp_path: Path) -> None:
    db, models, rows = await _migrated(tmp_path)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == 33
        cursor = await db.execute(
            f"SELECT {MODEL_COLUMNS}, tool_pictures, picture_tokens FROM model_settings"
            " ORDER BY id"
        )
        after = [tuple(row) for row in await cursor.fetchall()]
        assert [row[:-2] for row in after] == models
        assert [row[-2:] for row in after] == [(0, None), (0, None)]
        cursor = await db.execute(
            f"SELECT {ATTACHMENT_COLUMNS}, origin FROM attachments ORDER BY id"
        )
        after = [tuple(row) for row in await cursor.fetchall()]
        assert [row[:-1] for row in after] == rows
        assert {row[-1] for row in after} == {None}
        cursor = await db.execute("PRAGMA integrity_check")
        assert [row[0] for row in await cursor.fetchall()] == ["ok"]
        for table in ("model_settings", "attachments", "messages", "project_file_versions"):
            cursor = await db.execute(f"PRAGMA foreign_key_check({table})")
            assert await cursor.fetchall() == [], table
    finally:
        await db.close()


async def test_the_columns_on_a_fresh_database(tmp_path: Path) -> None:
    db_file = tmp_path / "fresh.db"
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA table_info(model_settings)")
        columns = {row["name"]: row for row in await cursor.fetchall()}
        flag = columns["tool_pictures"]
        assert (flag["type"], flag["notnull"], flag["dflt_value"]) == ("INTEGER", 1, "0")
        cost = columns["picture_tokens"]
        assert (cost["type"], cost["notnull"], cost["dflt_value"]) == ("INTEGER", 0, None)
        cursor = await db.execute("PRAGMA table_info(attachments)")
        origin = next(row for row in await cursor.fetchall() if row["name"] == "origin")
        assert (origin["type"], origin["notnull"], origin["dflt_value"]) == ("TEXT", 0, None)
        # A row that names neither column gets the defaults.
        await db.execute(
            "INSERT INTO endpoints (id, name, base_url, created_at) VALUES ('e', 'E', 'x', 't')"
        )
        await db.execute(
            "INSERT INTO model_settings (id, endpoint_id, model, context_length)"
            " VALUES ('ms', 'e', 'm', 8192)"
        )
        cursor = await db.execute("SELECT tool_pictures, picture_tokens FROM model_settings")
        assert tuple(await cursor.fetchone()) == (0, None)
    finally:
        await db.close()
