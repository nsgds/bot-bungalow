"""Migration 021 against a live-shaped database at user_version 20: two
users, a project with two chats and a message, another user's project.
Every row keeps its values and each project starts handing out mail numbers
at 1; the mail table carries the declared columns, keys and indexes; a
chat's delete leaves a piece with its snapshots, a message's delete clears
only the carrying link, the project's delete takes its mail, a piece can't
claim another owner's project or reuse a number, and every check comes back
clean."""

import shutil
from pathlib import Path

import aiosqlite
import pytest

from bungalow.db import MIGRATIONS_DIR, connect, run_migrations

MAIL_COLUMNS = {
    "id": ("TEXT", 0),
    "project_id": ("TEXT", 1),
    "owner_uid": ("TEXT", 1),
    "number": ("INTEGER", 1),
    "kind": ("TEXT", 1),
    "state": ("TEXT", 1),
    "hold": ("TEXT", 0),
    "reason": ("TEXT", 0),
    "sender_id": ("TEXT", 0),
    "sender_number": ("INTEGER", 0),
    "sender_title": ("TEXT", 0),
    "recipient_id": ("TEXT", 0),
    "recipient_number": ("INTEGER", 1),
    "recipient_title": ("TEXT", 1),
    "sender_turn_id": ("TEXT", 0),
    "sender_message_id": ("TEXT", 0),
    "call_id": ("TEXT", 0),
    "request_id": ("TEXT", 0),
    "request_number": ("INTEGER", 0),
    "text": ("TEXT", 1),
    "asked": ("INTEGER", 0),
    "delivered_in_message_id": ("TEXT", 0),
    "created_at": ("TEXT", 1),
    "queued_at": ("TEXT", 0),
    "delivered_at": ("TEXT", 0),
    "read_at": ("TEXT", 0),
    "closed_at": ("TEXT", 0),
}
MAIL_INDEXES = {
    "idx_mail_recipient",
    "idx_mail_sender",
    "idx_mail_sender_turn",
    "idx_mail_delivered_in",
    "idx_mail_request",
    "idx_mail_project",
    "idx_mail_owner",
}
PROJECT_COLUMNS = "id, owner_uid, name, next_chat_number, created_at, updated_at"


def _up_to(tmp_path: Path, name: str, last: int) -> Path:
    """A migrations directory holding 001 to ``last``."""
    folder = tmp_path / name
    folder.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("[0-9]*.sql")):
        if int(file.name[:3]) <= last:
            shutil.copy(file, folder / file.name)
    return folder


async def _seed_v20(db_file: Path, tmp_path: Path) -> list[tuple[object, ...]]:
    await run_migrations(db_file, _up_to(tmp_path, "older", 20))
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
            "INSERT INTO projects (id, owner_uid, name, next_chat_number, created_at, updated_at)"
            " VALUES ('p', 'u', 'P', 3, 't', 't'), ('q', 'v', 'Q', 1, 't', 't')"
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
        await db.commit()
        cursor = await db.execute(f"SELECT {PROJECT_COLUMNS} FROM projects ORDER BY id")
        return [tuple(row) for row in await cursor.fetchall()]
    finally:
        await db.close()


async def _migrated(tmp_path: Path) -> tuple[aiosqlite.Connection, list[tuple[object, ...]]]:
    db_file = tmp_path / "bungalow.db"
    projects = await _seed_v20(db_file, tmp_path)
    await run_migrations(db_file, _up_to(tmp_path, "with-021", 21))
    return await connect(db_file), projects


async def insert(db: aiosqlite.Connection, mail_id: str, number: int, **values: object) -> None:
    row = {
        "id": mail_id,
        "project_id": "p",
        "owner_uid": "u",
        "number": number,
        "kind": "note",
        "state": "delivered",
        "sender_id": "a",
        "sender_number": 1,
        "sender_title": "Planner",
        "recipient_id": "b",
        "recipient_number": 2,
        "recipient_title": "Researcher",
        "text": "hello",
        "delivered_in_message_id": "m",
        "created_at": "t",
    } | values
    columns = ", ".join(row)
    await db.execute(
        f"INSERT INTO mail ({columns}) VALUES ({', '.join('?' * len(row))})", tuple(row.values())
    )


async def test_migration_021_keeps_every_row_and_adds_the_mail_table(tmp_path: Path) -> None:
    db, projects = await _migrated(tmp_path)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == 21
        cursor = await db.execute(f"SELECT {PROJECT_COLUMNS}, next_mail_number FROM projects")
        after = sorted(tuple(row) for row in await cursor.fetchall())
        assert [row[:-1] for row in after] == projects
        assert {row[-1] for row in after} == {1}
        cursor = await db.execute("SELECT content FROM messages WHERE id = 'm'")
        assert (await cursor.fetchone())[0] == "hi"
        cursor = await db.execute("PRAGMA table_info(mail)")
        columns = {row["name"]: (row["type"], row["notnull"]) for row in await cursor.fetchall()}
        assert columns == MAIL_COLUMNS
        cursor = await db.execute("PRAGMA table_info(projects)")
        mail_number = [r for r in await cursor.fetchall() if r["name"] == "next_mail_number"]
        assert [(r["type"], r["notnull"], r["dflt_value"]) for r in mail_number] == [
            ("INTEGER", 1, "1")
        ]
        cursor = await db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'mail'"
            " AND name NOT LIKE 'sqlite_autoindex%'"
        )
        assert {row[0] for row in await cursor.fetchall()} == MAIL_INDEXES
        cursor = await db.execute("PRAGMA foreign_key_list(mail)")
        keys = {
            (row["table"], row["from"], row["to"], row["on_delete"])
            for row in await cursor.fetchall()
        }
        assert keys == {
            ("users", "owner_uid", "uid", "NO ACTION"),
            ("conversations", "sender_id", "id", "SET NULL"),
            ("conversations", "recipient_id", "id", "SET NULL"),
            ("mail", "request_id", "id", "SET NULL"),
            ("messages", "delivered_in_message_id", "id", "SET NULL"),
            ("projects", "project_id", "id", "CASCADE"),
            ("projects", "owner_uid", "owner_uid", "CASCADE"),
        }
        cursor = await db.execute("PRAGMA integrity_check")
        assert (await cursor.fetchone())[0] == "ok"
        cursor = await db.execute("PRAGMA foreign_key_check")
        assert await cursor.fetchall() == []
    finally:
        await db.close()


async def test_mail_outlives_its_chats_and_goes_with_its_project(tmp_path: Path) -> None:
    db, _ = await _migrated(tmp_path)
    try:
        await insert(db, "n1", 1)
        await insert(db, "n2", 2, kind="answer", request_id="n1", request_number=1, state="queued")
        await db.commit()
        await db.execute("DELETE FROM messages WHERE id = 'm'")
        await db.commit()
        cursor = await db.execute(
            "SELECT delivered_in_message_id, recipient_id FROM mail WHERE id = 'n1'"
        )
        assert tuple(await cursor.fetchone()) == (None, "b")
        await db.execute("DELETE FROM conversations WHERE id IN ('a', 'b')")
        await db.execute("DELETE FROM mail WHERE id = 'n1'")
        await db.commit()
        cursor = await db.execute(
            "SELECT sender_id, sender_number, sender_title, recipient_id, recipient_number,"
            " recipient_title, request_id, request_number FROM mail WHERE id = 'n2'"
        )
        assert tuple(await cursor.fetchone()) == (
            None, 1, "Planner", None, 2, "Researcher", None, 1
        )
        await db.execute("DELETE FROM projects WHERE id = 'p'")
        await db.commit()
        cursor = await db.execute("SELECT COUNT(*) FROM mail")
        assert (await cursor.fetchone())[0] == 0
    finally:
        await db.close()


async def test_a_piece_keeps_to_its_owners_project_and_its_number(tmp_path: Path) -> None:
    db, _ = await _migrated(tmp_path)
    try:
        await insert(db, "n1", 1)
        await db.commit()
        for mail_id, values in (
            ("dup", {"number": 1}),
            ("foreign", {"number": 2, "owner_uid": "v"}),
            ("nobody", {"number": 3, "project_id": "q"}),
        ):
            with pytest.raises(aiosqlite.IntegrityError):
                await insert(db, mail_id, **values)
            await db.rollback()
        # Numbers are per project: another project's 1 is its own.
        await insert(
            db,
            "other",
            1,
            project_id="q",
            owner_uid="v",
            sender_id=None,
            recipient_id=None,
            delivered_in_message_id=None,
        )
        await db.commit()
    finally:
        await db.close()
