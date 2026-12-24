"""The pending belt outside startup: a chat's pre-flight sweep withdraws its
``pending`` mail whose sending turn is gone, when nothing is live there; a
live chat's, and another chat's, are left for later."""

import httpx
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from mail_fixtures import app_db, fresh_db, new_chat, new_project, send_note, states
from test_messaging import garden
from test_tool_loop import send

from bungalow import mail, turns


async def orphan(conn, sender: str, recipient: str) -> str:
    inserted, _ = await send_note(conn, sender, recipient, "never landed", landing=False)
    await conn.execute("UPDATE mail SET sender_turn_id = 'gone' WHERE id = ?", (inserted.id,))
    await conn.commit()
    return inserted.id


async def test_a_sends_preflight_withdraws_its_chats_orphaned_pending_mail(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    conn = await app_db(app)
    try:
        dead = await orphan(conn, planner, researcher)
        elsewhere = await orphan(conn, researcher, planner)
    finally:
        await conn.close()
    fake_openai.script_stream(["ok"])
    response = await send(client, planner, "go on")
    assert response.status_code == 201, response.text
    conn = await app_db(app)
    try:
        assert await states(conn, dead, elsewhere) == ["withdrawn", "pending"]
        cursor = await conn.execute("SELECT reason FROM mail WHERE id = ?", (dead,))
        assert (await cursor.fetchone())[0] == "restart"
        # The other chat's goes at its own pre-flight (it can't land either).
        await conn.execute("UPDATE mail SET state = 'withdrawn' WHERE id = ?", (elsewhere,))
        await conn.commit()
    finally:
        await conn.close()


async def test_a_live_chats_pending_mail_stays(tmp_path) -> None:
    conn = await fresh_db(tmp_path)
    try:
        project = await new_project(conn)
        planner = await new_chat(conn, project, "Planner")
        researcher = await new_chat(conn, project, "Researcher")
        dead = await orphan(conn, planner, researcher)
        await turns.sweep_unfinished(conn, None, planner, running={planner})
        assert await states(conn, dead) == ["pending"]
        swept = await turns.sweep_unfinished(conn, None, planner, running=())
        assert await states(conn, dead) == ["withdrawn"] and swept.withdrawn == 1
        assert await mail.withdraw_orphaned(conn) == []
        await conn.commit()
    finally:
        await conn.close()


class _Recording:
    """A connection that records every statement it is asked to run."""

    def __init__(self, conn) -> None:
        self._conn = conn
        self.statements: list[str] = []

    def execute(self, sql: str, *args):
        self.statements.append(sql)
        return self._conn.execute(sql, *args)

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


async def test_a_preflight_with_nothing_orphaned_takes_no_write_lock(tmp_path) -> None:
    conn = await fresh_db(tmp_path)
    try:
        project = await new_project(conn)
        planner = await new_chat(conn, project, "Planner")
        researcher = await new_chat(conn, project, "Researcher")
        recording = _Recording(conn)
        await turns.sweep_unfinished(recording, None, planner, running=())
        assert "BEGIN IMMEDIATE" not in recording.statements
        # Control: with an orphan to withdraw, it takes the lock and withdraws.
        dead = await orphan(conn, planner, researcher)
        recording = _Recording(conn)
        swept = await turns.sweep_unfinished(recording, None, planner, running=())
        assert "BEGIN IMMEDIATE" in recording.statements
        assert swept.withdrawn == 1 and await states(conn, dead) == ["withdrawn"]
    finally:
        await conn.close()
