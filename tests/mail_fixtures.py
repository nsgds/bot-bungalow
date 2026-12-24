"""Mail fixtures: project chats and turns written straight into a database
(a tmp_path one, or the app's), notes and requests sent and landed through
``bungalow.mail`` as the step and landing commits will, turns carrying what
a plan chose, and the invariant every mail scenario ends on — no stranded
delivered mail."""

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiosqlite
from fastapi import FastAPI

from bungalow import mail
from bungalow.db import connect, db_path, run_migrations
from bungalow.streamhub import hub


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


async def fresh_db(tmp_path: Path) -> aiosqlite.Connection:
    db_file = tmp_path / "bungalow.db"
    await run_migrations(db_file)
    return await connect(db_file)


async def app_db(app: FastAPI) -> aiosqlite.Connection:
    return await connect(db_path(app.state.settings.data_dir))


async def seed_user(conn: aiosqlite.Connection, uid: str) -> None:
    await conn.execute(
        "INSERT OR IGNORE INTO users (uid, username, is_seen_admin, last_seen)"
        " VALUES (?, ?, 0, 't')",
        (uid, uid),
    )
    await conn.execute(
        "INSERT OR IGNORE INTO endpoints (id, name, base_url, created_at)"
        " VALUES ('ep-1', 'E', 'http://fake', 't')"
    )
    await conn.commit()


async def new_project(conn: aiosqlite.Connection, uid: str = "alice", name: str = "Garden") -> str:
    await seed_user(conn, uid)
    project_id = uuid4().hex
    await conn.execute(
        "INSERT INTO projects (id, owner_uid, name, created_at, updated_at)"
        " VALUES (?, ?, ?, 't', 't')",
        (project_id, uid, name),
    )
    await conn.commit()
    return project_id


async def new_chat(
    conn: aiosqlite.Connection, project_id: str, title: str, uid: str = "alice"
) -> str:
    """A project chat with the next number, as the create route hands it out."""
    cursor = await conn.execute(
        "UPDATE projects SET next_chat_number = next_chat_number + 1"
        " WHERE id = ? AND owner_uid = ? RETURNING next_chat_number - 1",
        (project_id, uid),
    )
    number = (await cursor.fetchone())[0]
    chat_id = uuid4().hex
    await conn.execute(
        "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, project_id,"
        " project_number, created_at, updated_at) VALUES (?, ?, 'ep-1', 'test-model', ?, ?, ?,"
        " 't', 't')",
        (chat_id, uid, title, project_id, number),
    )
    await conn.commit()
    return chat_id


async def start_turn(conn: aiosqlite.Connection, chat: str, content: str = "hi") -> str:
    """A user start row (its own turn), committed."""
    row_id = uuid4().hex
    await conn.execute(
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
        " VALUES (?, ?, 'user', ?, ?, ?)",
        (row_id, chat, content, now(), row_id),
    )
    await conn.commit()
    return row_id


async def step_row(conn: aiosqlite.Connection, chat: str, turn: str) -> str:
    """A step row of ``turn`` (an assistant row with calls), committed."""
    row_id = uuid4().hex
    await conn.execute(
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id,"
        " tool_calls) VALUES (?, ?, 'assistant', '', ?, ?, '[]')",
        (row_id, chat, now(), turn),
    )
    await conn.commit()
    return row_id


async def answer_row(conn: aiosqlite.Connection, chat: str, turn: str, content: str = "ok") -> str:
    row_id = uuid4().hex
    await conn.execute(
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
        " VALUES (?, ?, 'assistant', ?, ?, ?)",
        (row_id, chat, content, now(), turn),
    )
    await conn.commit()
    return row_id


async def send_note(
    conn: aiosqlite.Connection,
    sender: str,
    recipient: str,
    text: str = "a note",
    *,
    uid: str = "alice",
    turn: str | None = None,
    asked: bool = False,
    landing: bool = True,
    kind: str = "note",
    targets: Sequence[str] = (),
) -> tuple[mail.Inserted, str]:
    """A note (or a request, ``kind``) sent by a step of ``sender``'s turn (a
    new one unless given), inserted in that step's write transaction with
    the turn's ``targets``; ``landing`` then lands the turn (an answer row
    and ``land_turn`` in one commit). → ``(inserted, turn)``."""
    turn = turn or await start_turn(conn, sender, "please pass it on")
    step = await step_row(conn, sender, turn)
    await conn.execute("BEGIN IMMEDIATE")
    inserted = await mail.insert_pending(
        conn,
        owner_uid=uid,
        sender_id=sender,
        recipient_id=recipient,
        text=text,
        asked=asked,
        kind=kind,
        targets=targets,
        sender_turn_id=turn,
        sender_message_id=step,
        call_id=f"call-{uuid4().hex[:8]}",
    )
    await conn.commit()
    assert inserted is not None
    if landing:
        await land(conn, sender, turn, targets=targets)
    return inserted, turn


async def send_request(
    conn: aiosqlite.Connection,
    sender: str,
    recipient: str,
    text: str = "a question",
    **kwargs: Any,
) -> tuple[mail.Inserted, str]:
    """``send_note`` for a request."""
    return await send_note(conn, sender, recipient, text, kind="request", **kwargs)


async def land(
    conn: aiosqlite.Connection,
    chat: str,
    turn: str,
    *,
    targets: Sequence[str] = (),
    content: str | None = "done",
) -> mail.Landed:
    """``turn`` lands: its answer row (none when ``content`` is None: the
    change limit's kept end, its last row marked) and ``land_turn`` with the
    turn's ``targets`` in one commit."""
    await conn.execute("BEGIN IMMEDIATE")
    row_id = uuid4().hex
    if content is None:
        await conn.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id,"
            " tool_call_id, tool_name, turn_end) VALUES (?, ?, 'tool', 'ok', ?, ?, 'c',"
            " 'write_file', 'changes_limit')",
            (row_id, chat, now(), turn),
        )
    else:
        await conn.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
            " VALUES (?, ?, 'assistant', ?, ?, ?)",
            (row_id, chat, content, now(), turn),
        )
    landed = await mail.land_turn(conn, chat, turn, targets=targets)
    await conn.commit()
    return landed


async def take_up(
    conn: aiosqlite.Connection,
    chat: str,
    carry_ids: Sequence[str] = (),
    content: str = "",
    *,
    uid: str = "alice",
    room: int = 1_000_000,
) -> tuple[str, list[str], mail.Plan]:
    """A user turn in ``chat`` carrying ``carry_ids`` as the send route
    does: planned (``mail.plan``), chosen to fit ``room``, stored and
    claimed in its start row's insert transaction. → ``(start row id,
    claimed ids, plan)``; the turn's targets are ``plan.target_ids``."""
    planned = await mail.plan(conn, chat, carry_ids, owner_uid=uid)
    chosen = mail.select_carried(planned, room)
    assert chosen is not None
    row_id = uuid4().hex
    await conn.execute(
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
        " VALUES (?, ?, 'user', ?, ?, ?)",
        (row_id, chat, content, now(), row_id),
    )
    try:
        claimed = await mail.claim_carried(
            conn, chat, row_id, chosen, required=planned.required
        )
    except BaseException:
        await conn.rollback()
        raise
    await conn.commit()
    return row_id, claimed, planned


async def carry(
    conn: aiosqlite.Connection, chat: str, content: str = "go on"
) -> tuple[str, list[str]]:
    """A user turn in ``chat`` claiming everything waiting there, in its
    start row's insert transaction. → ``(start row id, claimed ids)``."""
    waiting = [piece.id for piece in await mail.waiting(conn, chat)]
    row_id = uuid4().hex
    await conn.execute(
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
        " VALUES (?, ?, 'user', ?, ?, ?)",
        (row_id, chat, content, now(), row_id),
    )
    claimed = await mail.claim(conn, chat, row_id, waiting)
    await conn.commit()
    return row_id, claimed


async def states(conn: aiosqlite.Connection, *ids: str) -> list[str]:
    out = []
    for mail_id in ids:
        cursor = await conn.execute("SELECT state FROM mail WHERE id = ?", (mail_id,))
        out.append((await cursor.fetchone())[0])
    return out


async def assert_no_stranded_mail(
    conn: aiosqlite.Connection, *, running: tuple[str, ...] = ()
) -> None:
    """No delivered piece that no turn will land or take back: the chats in
    ``running`` have a live turn that may be carrying theirs. And nothing a
    deleted chat sent waits to be carried."""
    found = await mail.stranded(conn, running=running)
    assert not found, [(p.id, p.recipient_id, p.delivered_in_message_id) for p in found]
    cursor = await conn.execute(
        "SELECT id FROM mail WHERE state = 'queued' AND kind IN ('note', 'request')"
        " AND sender_id IS NULL AND sender_number IS NOT NULL"
    )
    orphans = [row[0] for row in await cursor.fetchall()]
    assert not orphans, orphans


async def assert_app_has_no_stranded_mail(app: FastAPI) -> None:
    """The invariant on the app's database, the chats with a generation or
    a pre-flight in the hub counted as running — and no automatic start row
    left alone at the end of a chat no generation holds (a rollback that
    failed, whose mail no turn will land)."""
    conn = await app_db(app)
    try:
        cursor = await conn.execute(
            "SELECT DISTINCT recipient_id FROM mail"
            " WHERE state = 'delivered' AND recipient_id IS NOT NULL"
        )
        running = tuple(row[0] for row in await cursor.fetchall() if hub.busy(row[0]))
        await assert_no_stranded_mail(conn, running=running)
        cursor = await conn.execute(
            "SELECT m.conversation_id FROM messages m WHERE m.role = 'user'"
            " AND m.origin = 'auto' AND m.rowid = (SELECT m2.rowid FROM messages m2"
            " WHERE m2.conversation_id = m.conversation_id"
            " ORDER BY m2.created_at DESC, m2.rowid DESC LIMIT 1)"
        )
        lone = [row[0] for row in await cursor.fetchall() if not hub.busy(row[0])]
        assert not lone, lone
    finally:
        await conn.close()
