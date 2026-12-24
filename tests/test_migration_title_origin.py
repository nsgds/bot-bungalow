"""Migration 013 against a database at user_version 12: every existing row
gets a ``title_origin``, ``user`` exactly where the title is neither the
placeholder nor what the first send produced (the message text, or an
attachment-only message's first filename), and the column refuses any other
value."""

import shutil
from pathlib import Path

import aiosqlite
import pytest

from bungalow.db import MIGRATIONS_DIR, connect, run_migrations

LONG = "x" * 100


async def _seed_v12_database(db_file: Path, tmp_path: Path) -> None:
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("0[01][0-9]_*.sql")):
        if int(file.name[:3]) >= 13:
            continue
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
        rows = [
            ("placeholder", "New conversation"),
            ("auto", "what goes with leeks?"),
            ("auto-long", "x" * 60),
            ("renamed", "Soup ideas"),
            ("renamed-empty", "Named before sending"),
            ("attachment-only", "notes.txt"),
            ("attachment-renamed", "Tax docs"),
            ("attachment-gone", "Whatever it was"),
        ]
        for cid, title in rows:
            await db.execute(
                "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
                " updated_at) VALUES (?, 'u', 'e', 'm', ?, 't', 't')",
                (cid, title),
            )
        messages = [
            ("m1", "auto", "user", "what goes with leeks?", "t1"),
            ("m2", "auto", "assistant", "potatoes", "t2"),
            ("m3", "auto-long", "user", LONG, "t1"),
            ("m4", "renamed", "user", "what goes with leeks?", "t1"),
            ("m5", "renamed", "user", "Soup ideas", "t3"),  # a later turn never titles
            ("m6", "attachment-only", "user", "", "t1"),
            ("m7", "attachment-renamed", "user", "", "t1"),
            ("m8", "attachment-gone", "user", "", "t1"),
        ]
        await db.executemany(
            "INSERT INTO messages (id, conversation_id, role, content, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            messages,
        )
        await db.execute(
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, token_estimate, created_at)"
            " VALUES ('a1', 'm6', 'u', 'text', 'notes.txt', 'text/plain', 3,"
            " 'attachments/u/a1.txt', 1, 't1'),"
            " ('a2', 'm6', 'u', 'text', 'later.txt', 'text/plain', 3,"
            " 'attachments/u/a2.txt', 1, 't2'),"
            " ('a3', 'm7', 'u', 'text', 'receipts.txt', 'text/plain', 3,"
            " 'attachments/u/a3.txt', 1, 't1')"
        )
        await db.commit()
    finally:
        await db.close()


async def test_migration_013_backfills_title_origin(tmp_path: Path) -> None:
    db_file = tmp_path / "bungalow.db"
    await _seed_v12_database(db_file, tmp_path)
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert int((await cursor.fetchone())[0]) == 25
        cursor = await db.execute("SELECT id, title, title_origin FROM conversations")
        got = {row["id"]: (row["title"], row["title_origin"]) for row in await cursor.fetchall()}
        cursor = await db.execute("PRAGMA integrity_check")
        assert (await cursor.fetchone())[0] == "ok"
    finally:
        await db.close()
    assert {cid: origin for cid, (_, origin) in got.items()} == {
        "placeholder": "auto",
        "auto": "auto",
        "auto-long": "auto",
        "renamed": "user",
        "renamed-empty": "user",
        "attachment-only": "auto",
        "attachment-renamed": "user",
        "attachment-gone": "auto",
    }
    assert got["renamed"][0] == "Soup ideas"  # the backfill never touches a title


async def test_title_origin_refuses_other_values(tmp_path: Path) -> None:
    db_file = tmp_path / "bungalow.db"
    await run_migrations(db_file)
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
        cursor = await db.execute("SELECT title_origin FROM conversations WHERE id = 'c'")
        assert (await cursor.fetchone())["title_origin"] == "auto"
        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute("UPDATE conversations SET title_origin = 'typed' WHERE id = 'c'")
    finally:
        await db.close()
