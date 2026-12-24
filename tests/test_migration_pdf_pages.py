"""Migration 011 (M8.6, PDF pages) against a database at user_version 10:
it REBUILDS ``attachments`` to widen the ``kind`` CHECK, so what must
survive is every existing row and link, both indexes, the foreign keys —
``message_id``'s ON DELETE SET NULL still firing, the new ``source_id``
self-reference pointing at the renamed table — and a clean
``foreign_key_check``/``integrity_check``."""

import shutil
from pathlib import Path

from bungalow.db import MIGRATIONS_DIR, connect, run_migrations


async def _seed_v10_database(db_file: Path, tmp_path: Path) -> None:
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("0[01][0-9]_*.sql")):
        if int(file.name[:3]) >= 11:
            continue  # 011 is the migration under test; anything later rides the full run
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
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
            " updated_at) VALUES ('c', 'u', 'e', 'm', 'T', 't', 't')"
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at)"
            " VALUES ('m1', 'c', 'user', 'hi', 't')"
        )
        await db.execute(
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, token_estimate, created_at)"
            " VALUES ('linked', 'm1', 'u', 'image', 'cat.png', 'image/png', 4,"
            " 'attachments/u/l.png', 1024, 't1'),"
            " ('loose', NULL, 'u', 'text', 'n.txt', 'text/plain', 3, 'attachments/u/n.txt',"
            " 1, 't2')"
        )
        await db.commit()
    finally:
        await db.close()


async def test_migration_011_rebuilds_attachments_keeping_rows_links_and_indexes(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "bungalow.db"
    await _seed_v10_database(db_file, tmp_path)
    await run_migrations(db_file)  # the shipped set: 011 on top
    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert int((await cursor.fetchone())[0]) == 33
        cursor = await db.execute(
            "SELECT id, message_id, kind, source_id, page FROM attachments ORDER BY rowid"
        )
        assert [tuple(row) for row in await cursor.fetchall()] == [
            ("linked", "m1", "image", None, None),
            ("loose", None, "text", None, None),
        ]
        cursor = await db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'attachments'"
        )
        assert {row["name"] for row in await cursor.fetchall()} >= {
            "idx_attachments_message",
            "idx_attachments_source",
        }
        # The self-reference follows the RENAME; the message link keeps its clause.
        cursor = await db.execute("PRAGMA foreign_key_list(attachments)")
        fks = {(row["from"], row["table"], row["on_delete"]) for row in await cursor.fetchall()}
        assert ("source_id", "attachments", "SET NULL") in fks
        assert ("message_id", "messages", "SET NULL") in fks
        # The widened CHECK admits a document; the old kinds still work.
        await db.execute(
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, token_estimate, created_at) VALUES ('doc', NULL, 'u', 'document',"
            " 'r.pdf', 'application/pdf', 9, 'attachments/u/d.pdf', 2048, 't3')"
        )
        await db.execute(
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, token_estimate, created_at, source_id, page) VALUES ('pg', NULL,"
            " 'u', 'image', 'r p1.png', 'image/png', 9, 'attachments/u/p.png', 1024, 't3',"
            " 'doc', 1)"
        )
        await db.commit()
        # Deleting the message unlinks; deleting the document orphans its page as a plain image.
        await db.execute("DELETE FROM messages WHERE id = 'm1'")
        await db.execute("DELETE FROM attachments WHERE id = 'doc'")
        await db.commit()
        cursor = await db.execute(
            "SELECT id, message_id, source_id FROM attachments WHERE id IN ('linked', 'pg')"
            " ORDER BY id"
        )
        assert [tuple(row) for row in await cursor.fetchall()] == [
            ("linked", None, None),
            ("pg", None, None),
        ]
        assert await (await db.execute("PRAGMA foreign_key_check")).fetchall() == []
        cursor = await db.execute("PRAGMA integrity_check")
        assert (await cursor.fetchone())[0] == "ok"
    finally:
        await db.close()
