"""Migration 022 against a live-shaped database at user_version 21: two
users, a project with two chats, a start row, a note and a request between
them, another user's project. Every row keeps its values and the new
columns start empty; the chains table and the waits table carry the
declared columns, keys and indexes; a mail row's delete takes its waits
(either side), a chain's delete clears its mail's link, the project's delete
takes its chains and waits with its mail, a chain can't claim another
owner's project, and every check comes back clean."""

import shutil
from pathlib import Path

import aiosqlite
import pytest

from bungalow.db import MIGRATIONS_DIR, connect, run_migrations

CHAIN_COLUMNS = {
    "id": ("TEXT", 0),
    "project_id": ("TEXT", 1),
    "owner_uid": ("TEXT", 1),
    "started_in": ("TEXT", 0),
    "first_words": ("TEXT", 1),
    "created_at": ("TEXT", 1),
}
WAIT_COLUMNS = {"request_id": ("TEXT", 1), "sub_id": ("TEXT", 1)}
MAIL_ROWS = "id, number, kind, state, sender_id, recipient_id, text, delivered_in_message_id"


async def _seed_v21(db_file: Path, tmp_path: Path) -> tuple[list[tuple], list[tuple]]:
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("[0-9]*.sql")):
        if int(file.name[:3]) <= 21:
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
            " created_at, updated_at) VALUES ('p', 'u', 'P', 3, 3, 't', 't'),"
            " ('q', 'v', 'Q', 1, 1, 't', 't')"
        )
        await db.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, project_id,"
            " project_number, created_at, updated_at) VALUES"
            " ('a', 'u', 'e', 'm', 'Planner', 'p', 1, 't', 't'),"
            " ('b', 'u', 'e', 'm', 'Researcher', 'p', 2, 't', 't')"
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
            " VALUES ('m', 'b', 'user', 'hi', 't', 'm')"
        )
        for mail_id, number, kind, asked in (("n1", 1, "note", None), ("r1", 2, "note", 1)):
            await db.execute(
                "INSERT INTO mail (id, project_id, owner_uid, number, kind, state, sender_id,"
                " sender_number, sender_title, recipient_id, recipient_number, recipient_title,"
                " text, asked, delivered_in_message_id, created_at) VALUES (?, 'p', 'u', ?, ?,"
                " 'read', 'a', 1, 'Planner', 'b', 2, 'Researcher', 'x', ?, 'm', 't')",
                (mail_id, number, kind, asked),
            )
        await db.commit()
        cursor = await db.execute(f"SELECT {MAIL_ROWS} FROM mail ORDER BY number")
        mail_rows = [tuple(row) for row in await cursor.fetchall()]
        cursor = await db.execute("SELECT id, content, turn_id FROM messages")
        return mail_rows, [tuple(row) for row in await cursor.fetchall()]
    finally:
        await db.close()


async def _migrated(tmp_path: Path) -> tuple[aiosqlite.Connection, list[tuple], list[tuple]]:
    db_file = tmp_path / "bungalow.db"
    mail_rows, messages = await _seed_v21(db_file, tmp_path)
    await run_migrations(db_file)
    return await connect(db_file), mail_rows, messages


async def _columns(db: aiosqlite.Connection, table: str) -> dict[str, tuple[str, int]]:
    cursor = await db.execute(f"PRAGMA table_info({table})")
    return {row["name"]: (row["type"], row["notnull"]) for row in await cursor.fetchall()}


async def _keys(db: aiosqlite.Connection, table: str) -> set[tuple[str, str, str, str]]:
    cursor = await db.execute(f"PRAGMA foreign_key_list({table})")
    return {
        (row["table"], row["from"], row["to"], row["on_delete"]) for row in await cursor.fetchall()
    }


async def _indexes(db: aiosqlite.Connection, table: str) -> set[str]:
    cursor = await db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ?"
        " AND name NOT LIKE 'sqlite_autoindex%'",
        (table,),
    )
    return {row[0] for row in await cursor.fetchall()}


async def test_migration_022_keeps_every_row_and_adds_chains_and_waits(tmp_path: Path) -> None:
    db, mail_rows, messages = await _migrated(tmp_path)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == 25
        cursor = await db.execute(f"SELECT {MAIL_ROWS}, chain_id, asked FROM mail ORDER BY number")
        after = [tuple(row) for row in await cursor.fetchall()]
        assert [row[:-2] for row in after] == mail_rows
        # No chain for what came before, and a note sent asking stays a note.
        assert [row[-2:] for row in after] == [(None, None), (None, 1)]
        cursor = await db.execute("SELECT id, content, turn_id, chain_id FROM messages")
        assert [tuple(row) for row in await cursor.fetchall()] == [(*m, None) for m in messages]
        chains = await _columns(db, "mail_chains")
        assert {name: chains[name] for name in CHAIN_COLUMNS} == CHAIN_COLUMNS
        assert await _columns(db, "mail_waits") == WAIT_COLUMNS
        assert (await _columns(db, "mail"))["chain_id"] == ("TEXT", 0)
        assert (await _columns(db, "messages"))["chain_id"] == ("TEXT", 0)
        assert await _keys(db, "mail_chains") == {
            ("users", "owner_uid", "uid", "NO ACTION"),
            ("projects", "project_id", "id", "CASCADE"),
            ("projects", "owner_uid", "owner_uid", "CASCADE"),
        }
        assert await _keys(db, "mail_waits") == {
            ("mail", "request_id", "id", "CASCADE"),
            ("mail", "sub_id", "id", "CASCADE"),
        }
        assert ("mail_chains", "chain_id", "id", "SET NULL") in await _keys(db, "mail")
        # messages.chain_id is a plain id: no key toward the chains.
        assert not any(key[0] == "mail_chains" for key in await _keys(db, "messages"))
        assert await _indexes(db, "mail_chains") == {"idx_chains_owner"}
        assert await _indexes(db, "mail_waits") == {"idx_mail_waits_sub"}
        assert "idx_mail_chain" in await _indexes(db, "mail")
        cursor = await db.execute("PRAGMA index_list(mail_waits)")
        assert any(row["origin"] == "pk" for row in await cursor.fetchall())
        cursor = await db.execute("PRAGMA integrity_check")
        assert (await cursor.fetchone())[0] == "ok"
        cursor = await db.execute("PRAGMA foreign_key_check")
        assert await cursor.fetchall() == []
    finally:
        await db.close()


async def _chain_and_wait(db: aiosqlite.Connection) -> None:
    await db.execute(
        "INSERT INTO mail_chains (id, project_id, owner_uid, started_in, first_words, created_at)"
        " VALUES ('c1', 'p', 'u', 'm', 'Plan the garden', 't')"
    )
    await db.execute("UPDATE mail SET kind = 'request', asked = NULL, chain_id = 'c1'")
    await db.execute("UPDATE messages SET chain_id = 'c1' WHERE id = 'm'")
    await db.execute("INSERT INTO mail_waits (request_id, sub_id) VALUES ('n1', 'r1')")
    await db.commit()


async def _count(db: aiosqlite.Connection, table: str) -> int:
    cursor = await db.execute(f"SELECT COUNT(*) FROM {table}")
    return (await cursor.fetchone())[0]


async def test_waits_go_with_either_mail_row_and_a_chain_only_unlinks(tmp_path: Path) -> None:
    db, _, _ = await _migrated(tmp_path)
    try:
        await _chain_and_wait(db)
        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute("INSERT INTO mail_waits (request_id, sub_id) VALUES ('n1', 'r1')")
        await db.rollback()
        await db.execute("DELETE FROM mail WHERE id = 'r1'")
        await db.commit()
        assert await _count(db, "mail_waits") == 0
        await db.execute("INSERT INTO mail_waits (request_id, sub_id) VALUES ('n1', 'n1')")
        await db.commit()
        await db.execute("DELETE FROM mail WHERE id = 'n1'")
        await db.commit()
        assert await _count(db, "mail_waits") == 0
        await db.execute(
            "INSERT INTO mail (id, project_id, owner_uid, number, kind, state,"
            " recipient_number, recipient_title, text, created_at, chain_id)"
            " VALUES ('x', 'p', 'u', 9, 'answer', 'queued', 1, 'Planner', 'y', 't', 'c1')"
        )
        await db.commit()
        await db.execute("DELETE FROM mail_chains WHERE id = 'c1'")
        await db.commit()
        cursor = await db.execute("SELECT chain_id FROM mail WHERE id = 'x'")
        assert (await cursor.fetchone())[0] is None
        cursor = await db.execute("SELECT chain_id FROM messages WHERE id = 'm'")
        assert (await cursor.fetchone())[0] == "c1"  # a plain id, kept as written
    finally:
        await db.close()


async def test_a_project_delete_takes_its_chains_and_waits(tmp_path: Path) -> None:
    db, _, _ = await _migrated(tmp_path)
    try:
        await _chain_and_wait(db)
        await db.execute("DELETE FROM projects WHERE id = 'p'")
        await db.commit()
        for table in ("mail", "mail_chains", "mail_waits"):
            assert await _count(db, table) == 0, table
        cursor = await db.execute("PRAGMA foreign_key_check")
        assert await cursor.fetchall() == []
    finally:
        await db.close()


async def test_a_chain_keeps_to_its_owners_project(tmp_path: Path) -> None:
    db, _, _ = await _migrated(tmp_path)
    try:
        for values in (("c2", "p", "v"), ("c3", "q", "u"), ("c4", "nope", "u")):
            with pytest.raises(aiosqlite.IntegrityError):
                await db.execute(
                    "INSERT INTO mail_chains (id, project_id, owner_uid, first_words, created_at)"
                    " VALUES (?, ?, ?, 'w', 't')",
                    values,
                )
            await db.rollback()
        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute(
                "INSERT INTO mail_chains (id, project_id, owner_uid, created_at)"
                " VALUES ('c5', 'p', 'u', 't')"
            )
        await db.rollback()
        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute("UPDATE mail SET chain_id = 'missing' WHERE id = 'n1'")
        await db.rollback()
    finally:
        await db.close()
