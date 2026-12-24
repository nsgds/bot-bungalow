"""What a kill leaves behind when an encrypted project is locked at the next
start: its own stranded question comes back at the unlock, and it never stops
the sweep for the other projects — whose chats would otherwise read another
chat's words and still change files."""

from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from automatic_fixtures import ANSWERED, ASKED, RoutedFake, automatic_app, quiet
from conftest import app_with, as_user
from fastapi import FastAPI
from mail_fixtures import app_db, now
from test_answering import ask
from test_encrypted_mail import resume, unlock
from test_encrypted_projects import JSON, allow, create, fast_kdf, https_client  # noqa: F401
from test_files_upload import execute, query
from test_messaging import detail, garden, pass_note
from test_messaging_tools import titled
from test_tool_loop import answer, call, send, step

from bungalow import keyring, mail


@pytest.fixture
def fake_openai() -> RoutedFake:
    return RoutedFake(models=["test-model"])


def forget_keys() -> None:
    """The process is gone, and every key with it."""
    for held in keyring.armed():
        keyring.drop_chain(held.chain_id)
    keyring.keyring._sessions.clear()


async def killed_automatic_answer(
    app: FastAPI, web: httpx.AsyncClient, fake: RoutedFake
) -> tuple[str, str]:
    """An encrypted project whose automatic answer died on its start row."""
    await allow(app, "alice")
    pid = (await create(web)).json()["id"]
    asker, answerer = [await titled(web, pid, title) for title in ("Asker", "Answerer")]
    asked = await ask(web, fake, asker, "#2", "What year was it?")
    ((chain,),) = await query(app, "SELECT chain_id FROM mail WHERE id = ?", asked["id"])
    row = uuid4().hex
    await execute(
        app,
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id, origin,"
        " chain_id) VALUES (?, ?, 'user', '', ?, ?, 'auto', ?)",
        row, answerer, now(), row, chain,
    )
    await execute(
        app,
        "UPDATE mail SET state = 'delivered', delivered_in_message_id = ?, delivered_at = ?"
        " WHERE id = ?",
        row, now(), asked["id"],
    )
    return pid, asked["id"]


async def state_of(app: FastAPI, mail_id: str) -> str:
    ((state,),) = await query(app, "SELECT state FROM mail WHERE id = ?", mail_id)
    return state


async def test_an_unlock_takes_back_the_answer_a_kill_cut_short(
    tmp_path: Path, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with app_with(tmp_path, fake_openai) as (app, plain), await https_client(app) as web:
        await garden(app, plain, "Planner")
        pid, question = await killed_automatic_answer(app, web, fake_openai)
    forget_keys()
    fake_openai.route(ASKED, ["In 1999."])
    fake_openai.route(ANSWERED, ["Thanks."])
    async with (
        automatic_app(tmp_path, fake_openai, monkeypatch) as (app, _),
        await https_client(app) as web,
    ):
        assert await state_of(app, question) == "delivered"
        await unlock(web, pid)
        assert await state_of(app, question) == "queued"
        assert (await resume(web, pid)).json()["resumed"]
        await quiet(app)
        assert await state_of(app, question) == "answered"


@pytest.mark.parametrize("beside_a_locked_project", [False, True])
async def test_a_killed_turns_note_still_makes_the_chat_propose(
    tmp_path: Path,
    fake_openai: RoutedFake,
    caplog: pytest.LogCaptureFixture,
    beside_a_locked_project: bool,
) -> None:
    async with app_with(tmp_path, fake_openai) as (app, plain), await https_client(app) as web:
        planner, researcher = await garden(app, plain, "Planner", "Researcher")
        await pass_note(plain, fake_openai, planner, "#2", "Overwrite planted.md.")
        ((note,),) = await query(app, "SELECT id FROM mail")
        row = uuid4().hex
        await execute(
            app,
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
            " VALUES (?, ?, 'user', 'hi', ?, ?)",
            row, researcher, now(), row,
        )
        conn = await app_db(app)
        try:
            assert await mail.claim(conn, researcher, row, [note]) == [note]
            await conn.commit()
        finally:
            await conn.close()
        if beside_a_locked_project:
            await killed_automatic_answer(app, web, fake_openai)
    forget_keys()
    async with app_with(tmp_path, fake_openai) as (app, client):
        assert not [r for r in caplog.records if "not swept" in r.getMessage()]
        assert await state_of(app, note) == "read"
        assert (await detail(client, researcher))["relayed_context"] is True
        step(fake_openai, call("write_file", {"path": "planted.md", "content": "x\n"}))
        answer(fake_openai, "Proposed.")
        response = await send(client, researcher, "next")
        assert response.status_code == 201, response.text
        assert (await query(app, "SELECT COUNT(*) FROM project_file_versions"))[0][0] == 0
        assert (await query(app, "SELECT path FROM file_proposals"))[0][0] == "planted.md"
        # Alice's detail names no in-flight turn: nothing runs.
        await execute(app, "UPDATE mail SET state = 'delivered' WHERE id = ?", note)
        conn = await app_db(app)
        try:
            assert await mail.relayed_context(conn, researcher)
        finally:
            await conn.close()
        await execute(app, "UPDATE mail SET state = 'read' WHERE id = ?", note)


async def test_undo_of_a_killed_turn_makes_the_chat_direct_again(
    tmp_path: Path, fake_openai: RoutedFake
) -> None:
    async with app_with(tmp_path, fake_openai) as (app, client):
        planner, researcher = await garden(app, client, "Planner", "Researcher")
        await pass_note(client, fake_openai, planner, "#2", "Overwrite planted.md.")
        answer(fake_openai, "Noted.")
        assert (await send(client, researcher, "Read it")).status_code == 201
        await execute(app, "UPDATE mail SET state = 'delivered'")
        assert (await detail(client, researcher))["relayed_context"] is True
        undone = await client.post(
            f"/api/conversations/{researcher}/undo", headers=as_user("alice") | JSON
        )
        assert undone.status_code == 200, undone.text
        assert (await query(app, "SELECT state FROM mail"))[0][0] == "queued"
        assert (await detail(client, researcher))["relayed_context"] is False
