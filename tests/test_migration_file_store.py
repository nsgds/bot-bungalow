"""Migration 016 (M9.2a, the project file store) against a live-shaped
database at user_version 15: two users with projects and chats, linked and
unlinked attachments and a PDF document with its page rows. The rebuilt
``attachments`` keeps every row and column, both old indexes and its foreign
keys; the new tables' composite keys refuse cross-user references and a
file's version numbers are unique; the name index folds by ``name_key`` at
the root and in a folder; a deep folder chain cascades and detaches its
versions; and every check comes back clean."""

import shutil
import sqlite3
from pathlib import Path

import aiosqlite
import pytest

from bungalow.db import MIGRATIONS_DIR, connect, run_migrations

ATTACHMENT_COLUMNS = (
    "id, message_id, user_uid, kind, filename, mime, size, stored_path, token_estimate,"
    " created_at, source_id, page"
)


async def _seed_v15(db_file: Path, tmp_path: Path) -> list[tuple[object, ...]]:
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("[0-9]*.sql")):
        if int(file.name[:3]) < 16:
            shutil.copy(file, older / file.name)
    await run_migrations(db_file, older)
    db = await connect(db_file)
    try:
        for uid in ("u", "w"):
            await db.execute(
                "INSERT INTO users (uid, username, is_seen_admin, last_seen)"
                " VALUES (?, ?, 0, 't')",
                (uid, uid),
            )
        await db.execute(
            "INSERT INTO endpoints (id, name, base_url, created_at) VALUES ('e', 'E', 'x', 't')"
        )
        for project, owner in (("p1", "u"), ("p2", "w")):
            await db.execute(
                "INSERT INTO projects (id, owner_uid, name, created_at, updated_at)"
                " VALUES (?, ?, 'P', 't', 't')",
                (project, owner),
            )
            await db.execute(
                "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, project_id,"
                " project_number, created_at, updated_at) VALUES (?, ?, 'e', 'm', 'T', ?, 1,"
                " 't', 't')",
                (f"c-{project}", owner, project),
            )
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at)"
                " VALUES (?, ?, 'user', 'hi', 't')",
                (f"m-{project}", f"c-{project}"),
            )
        await db.execute(
            f"INSERT INTO attachments ({ATTACHMENT_COLUMNS}) VALUES"
            " ('img', 'm-p1', 'u', 'image', 'cat.png', 'image/png', 4, 'attachments/u/i.png',"
            "  1024, 't1', NULL, NULL),"
            " ('doc', 'm-p1', 'u', 'document', 'r.pdf', 'application/pdf', 9,"
            "  'attachments/u/d.pdf', 2048, 't2', NULL, NULL),"
            " ('pg1', 'm-p1', 'u', 'image', 'r p1.png', 'image/png', 5, 'attachments/u/1.png',"
            "  1024, 't2', 'doc', 1),"
            " ('pg2', 'm-p1', 'u', 'image', 'r p2.jpg', 'image/jpeg', 6, 'attachments/u/2.jpg',"
            "  1024, 't2', 'doc', 2),"
            " ('loose', NULL, 'w', 'text', 'n.txt', 'text/plain', 3, 'attachments/w/n.txt',"
            "  1, 't3', NULL, NULL)"
        )
        await db.commit()
        cursor = await db.execute(f"SELECT {ATTACHMENT_COLUMNS} FROM attachments ORDER BY id")
        return [tuple(row) for row in await cursor.fetchall()]
    finally:
        await db.close()


async def _migrated(tmp_path: Path) -> tuple[aiosqlite.Connection, list[tuple[object, ...]]]:
    db_file = tmp_path / "bungalow.db"
    before = await _seed_v15(db_file, tmp_path)
    await run_migrations(db_file)
    return await connect(db_file), before


async def _blob(db: aiosqlite.Connection, blob_id: str, owner: str, sha: str) -> None:
    await db.execute(
        "INSERT INTO file_blobs (id, owner_uid, sha256, size, created_at) VALUES (?, ?, ?, 1, 't')",
        (blob_id, owner, sha),
    )


async def _entry(
    db: aiosqlite.Connection,
    entry_id: str,
    project: str,
    owner: str,
    parent: str | None,
    kind: str,
    key: str,
) -> None:
    await db.execute(
        "INSERT INTO project_entries (id, project_id, owner_uid, parent_id, kind, name, name_key,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 't', 't')",
        (entry_id, project, owner, parent, kind, key, key),
    )


async def _version(
    db: aiosqlite.Connection,
    version_id: str,
    project: str,
    owner: str,
    entry: str,
    blob: str,
    number: int = 1,
) -> None:
    await db.execute(
        "INSERT INTO project_file_versions (id, project_id, owner_uid, entry_id, number, blob_id,"
        " size, action, reader, created_at) VALUES (?, ?, ?, ?, ?, ?, 1, 'uploaded', 'text', 't')",
        (version_id, project, owner, entry, number, blob),
    )


async def test_migration_016_keeps_every_attachment_and_its_links(tmp_path: Path) -> None:
    db, before = await _migrated(tmp_path)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == 25
        cursor = await db.execute(f"SELECT {ATTACHMENT_COLUMNS} FROM attachments ORDER BY id")
        assert [tuple(row) for row in await cursor.fetchall()] == before
        cursor = await db.execute("SELECT COUNT(*) FROM attachments WHERE version_id IS NOT NULL")
        assert (await cursor.fetchone())[0] == 0
        cursor = await db.execute("PRAGMA foreign_key_list(attachments)")
        fks = {
            (row["from"], row["table"], row["to"], row["on_delete"])
            for row in await cursor.fetchall()
        }
        assert fks == {
            ("message_id", "messages", "id", "SET NULL"),
            ("user_uid", "users", "uid", "NO ACTION"),
            ("source_id", "attachments", "id", "SET NULL"),  # follows the RENAME
            ("user_uid", "project_file_versions", "owner_uid", "NO ACTION"),
            ("version_id", "project_file_versions", "id", "NO ACTION"),
        }
        cursor = await db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'attachments'"
        )
        indexes = {row["name"] for row in await cursor.fetchall()}
        assert {"idx_attachments_message", "idx_attachments_source"} <= indexes
        assert "idx_attachments_version" in indexes
        assert "idx_attachments_orphans" not in indexes  # 005 dropped it on purpose
        # The links still fire: a message delete unlinks, a document delete orphans its pages.
        await db.execute("DELETE FROM messages WHERE id = 'm-p1'")
        await db.execute("DELETE FROM attachments WHERE id = 'doc'")
        await db.commit()
        cursor = await db.execute(
            "SELECT id, message_id, source_id FROM attachments WHERE id IN ('img', 'pg1')"
            " ORDER BY id"
        )
        assert [tuple(row) for row in await cursor.fetchall()] == [
            ("img", None, None),
            ("pg1", None, None),
        ]
        assert await (await db.execute("PRAGMA foreign_key_check")).fetchall() == []
        assert (await (await db.execute("PRAGMA integrity_check")).fetchone())[0] == "ok"
    finally:
        await db.close()


async def test_a_row_owns_bytes_xor_references_a_version(tmp_path: Path) -> None:
    db, _ = await _migrated(tmp_path)
    try:
        await _blob(db, "b1", "u", "h1")
        await _entry(db, "f1", "p1", "u", None, "file", "a.txt")
        await _version(db, "v1", "p1", "u", "f1", "b1")
        insert = (
            "INSERT INTO attachments (id, user_uid, kind, filename, mime, size, stored_path,"
            " created_at, version_id) VALUES (?, 'u', 'text', 'a.txt', 'text/plain', 1, ?, 't', ?)"
        )
        for row_id, path, version in (("neither", None, None), ("both", "attachments/u/x", "v1")):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                await db.execute(insert, (row_id, path, version))
        await db.execute(insert, ("staged", None, "v1"))
        await db.commit()
        # A referenced version cannot be deleted from under its attachment.
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            await db.execute("DELETE FROM project_file_versions WHERE id = 'v1'")
    finally:
        await db.close()


async def test_composite_keys_refuse_cross_user_references(tmp_path: Path) -> None:
    db, _ = await _migrated(tmp_path)
    try:
        await _blob(db, "bu", "u", "same")
        await _blob(db, "bw", "w", "same")  # the same content per user: never shared
        await db.commit()
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            await _blob(db, "bu2", "u", "same")
        await _entry(db, "fu", "p1", "u", None, "file", "a")
        # An entry in another user's project, and a version on another user's blob.
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            await _entry(db, "stolen", "p2", "u", None, "file", "b")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            await _version(db, "vx", "p1", "u", "fu", "bw")
        await _version(db, "vu", "p1", "u", "fu", "bu")
        await db.commit()
        # u's version, on u's blob and entry, filed under w's project.
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            await _version(db, "vp", "p2", "u", "fu", "bu", number=2)
        # A file's version numbers are unique.
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            await _version(db, "vu2", "p1", "u", "fu", "bu")
        # An attachment of w's referencing u's version.
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            await db.execute(
                "INSERT INTO attachments (id, user_uid, kind, filename, mime, size, created_at,"
                " version_id) VALUES ('x', 'w', 'text', 'a', 'text/plain', 1, 't', 'vu')"
            )
        # A parent in another project.
        await _entry(db, "dir-w", "p2", "w", None, "folder", "d")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            await _entry(db, "child", "p1", "u", "dir-w", "file", "c")
    finally:
        await db.close()


async def test_the_name_index_holds_at_the_root_and_in_a_folder(tmp_path: Path) -> None:
    db, _ = await _migrated(tmp_path)
    try:
        await _entry(db, "a", "p1", "u", None, "file", "notes.md")
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            await _entry(db, "b", "p1", "u", None, "folder", "notes.md")  # NULL parent too
        await _entry(db, "d", "p1", "u", None, "folder", "docs")
        await _entry(db, "c", "p1", "u", "d", "file", "notes.md")  # another folder: fine
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            await _entry(db, "e", "p1", "u", "d", "file", "notes.md")
        await _entry(db, "f", "p2", "w", None, "file", "notes.md")  # another project: fine
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            await _entry(db, "g", "p1", "u", None, "link", "other")
    finally:
        await db.close()


async def test_a_deep_folder_chain_cascades_and_detaches_its_versions(tmp_path: Path) -> None:
    db, _ = await _migrated(tmp_path)
    try:
        parent = None
        for depth in range(16):
            await _entry(db, f"d{depth}", "p1", "u", parent, "folder", f"d{depth}")
            parent = f"d{depth}"
        await _entry(db, "leaf", "p1", "u", parent, "file", "leaf.txt")
        await _blob(db, "b", "u", "h")
        await _version(db, "v", "p1", "u", "leaf", "b")
        await db.commit()
        cursor = await db.execute("SELECT reader_rev, hidden_at FROM project_file_versions")
        assert tuple(await cursor.fetchone()) == (1, None)
        await db.execute("DELETE FROM project_entries WHERE id = 'd0'")
        await db.commit()
        cursor = await db.execute("SELECT COUNT(*) FROM project_entries")
        assert (await cursor.fetchone())[0] == 0
        cursor = await db.execute("SELECT id, entry_id, project_id FROM project_file_versions")
        assert tuple(await cursor.fetchone()) == ("v", None, "p1")
        # The project's delete takes its versions with it.
        await db.execute("DELETE FROM projects WHERE id = 'p1'")
        await db.commit()
        cursor = await db.execute("SELECT COUNT(*) FROM project_file_versions")
        assert (await cursor.fetchone())[0] == 0
        assert await (await db.execute("PRAGMA foreign_key_check")).fetchall() == []
    finally:
        await db.close()
