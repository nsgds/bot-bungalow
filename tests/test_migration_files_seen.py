"""Migration 024 against a live-shaped database at user_version 23: two
users' projects, a file in one with an upload and a later model write, a
folder above it. Every row keeps its values; every project's files_seen_at
is the migration's time, in the app's microsecond UTC form, so nothing
reads as changed at the deploy; a project made after it starts with none
(never looked); and every check comes back clean."""

import shutil
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from bungalow import filestore
from bungalow.db import MIGRATIONS_DIR, connect, run_migrations

PROJECT_ROWS = "id, owner_uid, name, next_chat_number, next_mail_number, created_at, updated_at"
VERSION_ROWS = "id, entry_id, number, action, turn_id, created_at"


async def _seed_v23(db_file: Path, tmp_path: Path) -> dict[str, list[tuple]]:
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("[0-9]*.sql")):
        if int(file.name[:3]) <= 23:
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
            " created_at, updated_at) VALUES"
            " ('p', 'u', 'P', 2, 1, '2026-09-01T10:00:00+00:00', '2026-09-30T08:00:00+00:00'),"
            " ('q', 'v', 'Q', 1, 1, '2026-09-02T10:00:00+00:00', '2026-09-02T10:00:00+00:00')"
        )
        await db.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, project_id,"
            " project_number, created_at, updated_at) VALUES"
            " ('a', 'u', 'e', 'm', 'Planner', 'p', 1, 't', 't')"
        )
        await db.execute(
            "INSERT INTO file_blobs (id, owner_uid, sha256, size, created_at) VALUES"
            " ('b1', 'u', 's1', 1, 't'), ('b2', 'u', 's2', 1, 't')"
        )
        await db.execute(
            "INSERT INTO project_entries (id, project_id, owner_uid, parent_id, kind, name,"
            " name_key, created_at, updated_at) VALUES"
            " ('d', 'p', 'u', NULL, 'folder', 'docs', 'docs', 't', 't'),"
            " ('f', 'p', 'u', 'd', 'file', 'plan.md', 'plan.md', 't', 't')"
        )
        await db.execute(
            "INSERT INTO project_file_versions (id, project_id, owner_uid, entry_id, number,"
            " blob_id, size, action, reader, created_at, conversation_id, turn_id, message_id)"
            " VALUES ('v1', 'p', 'u', 'f', 1, 'b1', 1, 'uploaded', 'text',"
            " '2026-09-29T10:00:00+00:00', NULL, NULL, NULL),"
            " ('v2', 'p', 'u', 'f', 2, 'b2', 1, 'edited', 'text',"
            " '2026-09-30T08:00:00.654321+00:00', 'a', 'turn', 'row')"
        )
        await db.commit()
        out: dict[str, list[tuple]] = {}
        for table, columns in (("projects", PROJECT_ROWS), ("project_file_versions", VERSION_ROWS)):
            cursor = await db.execute(f"SELECT {columns} FROM {table} ORDER BY id")
            out[table] = [tuple(row) for row in await cursor.fetchall()]
        cursor = await db.execute("PRAGMA table_info(projects)")
        assert "files_seen_at" not in {row["name"] for row in await cursor.fetchall()}
        return out
    finally:
        await db.close()


async def _migrated(
    tmp_path: Path,
) -> tuple[aiosqlite.Connection, dict[str, list[tuple]], str, str]:
    db_file = tmp_path / "bungalow.db"
    before = await _seed_v23(db_file, tmp_path)
    start = datetime.now(UTC).isoformat(timespec="microseconds")
    await run_migrations(db_file)
    end = datetime.now(UTC).isoformat(timespec="microseconds")
    return await connect(db_file), before, start, end


async def test_migration_024_stamps_every_project_as_seen_at_the_deploy(tmp_path: Path) -> None:
    db, before, start, end = await _migrated(tmp_path)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == 33
        for table, rows in before.items():
            columns = {"projects": PROJECT_ROWS, "project_file_versions": VERSION_ROWS}[table]
            cursor = await db.execute(f"SELECT {columns} FROM {table} ORDER BY id")
            assert [tuple(row) for row in await cursor.fetchall()] == rows, table

        cursor = await db.execute("PRAGMA table_info(projects)")
        columns = {
            row["name"]: (row["type"], row["notnull"], row["dflt_value"])
            for row in await cursor.fetchall()
        }
        assert columns["files_seen_at"] == ("TEXT", 0, None)
        cursor = await db.execute("SELECT id, files_seen_at FROM projects ORDER BY id")
        stamps = dict(tuple(row) for row in await cursor.fetchall())
        assert set(stamps) == {"p", "q"}
        for value in stamps.values():
            # Its own time, in the form the app writes and compares.
            assert start[:23] <= value[:23] <= end[:23], (start, value, end)
            assert datetime.fromisoformat(value).utcoffset().total_seconds() == 0
            assert len(value) == len(start) and value.endswith("+00:00")
        # The model's write from before it reads as seen: nothing is marked.
        assert await filestore.changed_unseen(db, "p", "u") == set()
        assert await filestore.changed_unseen_counts(db, "u") == {}

        cursor = await db.execute("PRAGMA integrity_check")
        assert (await cursor.fetchone())[0] == "ok"
        cursor = await db.execute("PRAGMA foreign_key_check")
        assert await cursor.fetchall() == []
    finally:
        await db.close()


async def test_a_project_made_after_it_has_never_been_looked_at(tmp_path: Path) -> None:
    db, _, _, _ = await _migrated(tmp_path)
    try:
        await db.execute(
            "INSERT INTO projects (id, owner_uid, name, created_at, updated_at)"
            " VALUES ('n', 'u', 'New', 't', 't')"
        )
        await db.execute(
            "INSERT INTO project_entries (id, project_id, owner_uid, parent_id, kind, name,"
            " name_key, created_at, updated_at) VALUES"
            " ('g', 'n', 'u', NULL, 'file', 'x.md', 'x.md', 't', 't')"
        )
        await db.execute(
            "INSERT INTO project_file_versions (id, project_id, owner_uid, entry_id, number,"
            " blob_id, size, action, reader, created_at, turn_id, message_id)"
            " VALUES ('w1', 'n', 'u', 'g', 1, 'b1', 1, 'created', 'text',"
            " '2000-01-01T00:00:00+00:00', 'turn', 'row')"
        )
        await db.commit()
        cursor = await db.execute("SELECT files_seen_at FROM projects WHERE id = 'n'")
        assert (await cursor.fetchone())[0] is None
        # Never looked: even the oldest model write is marked.
        assert await filestore.changed_unseen(db, "n", "u") == {"g"}
        assert await filestore.changed_unseen_counts(db, "u") == {"n": 1}
        # And a write after the stamp marks the old project's file and folder.
        await db.execute(
            "INSERT INTO project_file_versions (id, project_id, owner_uid, entry_id, number,"
            " blob_id, size, action, reader, created_at, turn_id, message_id)"
            " VALUES ('v3', 'p', 'u', 'f', 3, 'b1', 1, 'written', 'text', ?, 'later', 'row2')",
            (datetime.now(UTC).isoformat(),),
        )
        await db.commit()
        assert await filestore.changed_unseen(db, "p", "u") == {"f", "d"}
        assert await filestore.changed_unseen_counts(db, "u") == {"n": 1, "p": 1}
        assert await filestore.changed_unseen_counts(db, "v") == {}
    finally:
        await db.close()
