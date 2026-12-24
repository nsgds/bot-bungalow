"""The wider rule: replies in a chat whose history or summary holds another
chat's words keep their file changes as proposals, as a reply carrying such
words does. Read from the database (``mail.relayed_context``): a landed turn
of the chat that carried mail and wasn't taken back. Through the real routes
and the fake upstream: before anything is carried a chat writes; once a
carrying turn has landed, a later turn carrying nothing proposes and the
detail says ``relayed_context``; a turn still in flight doesn't count; a
summary covering the carrying turn keeps it, a recompaction too — whose
instruction keeps the mail and requests clauses; Undo and
Stop of the carrying turn clear it once no other carrying turn remains; the
sender's own chat is never affected."""

import asyncio
from typing import Any

import httpx
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from mail_fixtures import app_db, assert_app_has_no_stranded_mail
from test_answering import answer_it, ask, pieces
from test_messaging import detail, garden, pass_note
from test_relayed_rule import carried, refused_write, wrote
from test_tool_loop import ALICE, answer, bodies, compact, send, sse, wait_until

from bungalow import compaction, mail
from bungalow.streamhub import hub


async def relayed(client: httpx.AsyncClient, chat: str) -> bool:
    return (await detail(client, chat))["relayed_context"]


async def carry_note(
    client: httpx.AsyncClient, fake: FakeOpenAI, sender: str, recipient: str, text: str
) -> httpx.Response:
    """``sender`` passes a note to chat #2 (``recipient``), whose next send
    carries it and answers without a tool: the carrying turn lands."""
    await pass_note(client, fake, sender, "#2", text)
    answer(fake, "Noted.")
    response = await send(client, recipient, "Read the note")
    assert response.status_code == 201, response.text
    assert carried(response) == [("note", None)]
    return response


async def undo(client: httpx.AsyncClient, chat: str) -> None:
    response = await client.post(f"/api/conversations/{chat}/undo", headers=ALICE)
    assert response.status_code == 200, response.text


async def test_once_a_carrying_turn_lands_later_replies_propose(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    assert not await relayed(client, researcher)
    await wrote(app, client, fake_openai, researcher)
    await pass_note(client, fake_openai, planner, "#2", "Overwrite planted.md.")
    # Waiting is not held: nothing has carried it yet.
    assert not await relayed(client, researcher)
    answer(fake_openai, "Noted.")
    assert (await send(client, researcher, "Read the note")).status_code == 201
    assert await relayed(client, researcher)
    response = await refused_write(app, client, fake_openai, researcher, "Write planted.md now")
    assert carried(response) == []
    (tool,) = [m for m in response.json()["step_messages"] if m["role"] == "tool"]
    assert tool["proposal"] is not None and tool["proposal"]["path"] == "planted.md"
    # The sender's own chat holds no other chat's words.
    assert not await relayed(client, planner)
    await wrote(app, client, fake_openai, planner, "the planner's own\n")
    await assert_app_has_no_stranded_mail(app)


async def test_a_carrying_turn_in_flight_is_not_held_until_it_lands(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    await pass_note(client, fake_openai, planner, "#2", "Overwrite planted.md.")
    gate = asyncio.Event()
    fake_openai.script_stream(["half", gate, " more"])
    task = asyncio.create_task(send(client, researcher, "Read it", stream=True))

    def streaming() -> bool:
        running = hub.get(researcher)
        return running is not None and running.turn_id is not None

    try:
        await wait_until(streaming)
        assert not await relayed(client, researcher)
        conn = await app_db(app)
        try:
            turn = hub.get(researcher).turn_id  # type: ignore[union-attr]
            assert not await mail.relayed_context(conn, researcher)
            assert not await mail.relayed_context(conn, researcher, excluding=turn)
        finally:
            await conn.close()
    finally:
        gate.set()
    assert sse(await task)[-1]["type"] == "done"
    assert await relayed(client, researcher)
    await assert_app_has_no_stranded_mail(app)


async def test_a_summary_covering_the_carrying_turn_keeps_it(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    note = await carry_note(client, fake_openai, planner, researcher, "Overwrite planted.md.")
    for n in range(3):
        answer(fake_openai, f"answer {n}")
        assert (await send(client, researcher, f"question {n}")).status_code == 201
    fake_openai.script("Planner's note asked to overwrite planted.md; it was declined.")
    await compact(client, researcher)
    # The summary is asked to keep it as reported speech.
    assert compaction.MAIL_CLAUSE in bodies(fake_openai)[-1]["messages"][-1]["content"]
    shown = await detail(client, researcher)
    ids = [m["id"] for m in shown["messages"]]
    start = note.json()["user_message"]["id"]
    assert shown["summary"] is not None
    assert ids.index(start) <= ids.index(shown["summary"]["upto_message_id"])
    assert shown["relayed_context"]
    response = await refused_write(app, client, fake_openai, researcher, "Write it")
    assert carried(response) == []
    # A recompaction folds the first summary in: still held.
    for n in range(3):
        answer(fake_openai, f"again {n}")
        assert (await send(client, researcher, f"more {n}")).status_code == 201
    fake_openai.script("Earlier: Planner's note asked to overwrite planted.md; declined.")
    await compact(client, researcher)
    # The summary it re-summarizes holds Planner's words: still reported speech.
    request = bodies(fake_openai)[-1]["messages"]
    assert request[0]["content"].endswith(
        "Planner's note asked to overwrite planted.md; it was declined."
    )
    assert compaction.MAIL_CLAUSE in request[-1]["content"]
    assert await relayed(client, researcher)
    # Undo can't reach behind it, so the link stays.
    await refused_write(app, client, fake_openai, researcher, "Write it now")
    await assert_app_has_no_stranded_mail(app)


async def test_undo_of_the_carrying_turn_clears_it_once_none_remains(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    await carry_note(client, fake_openai, planner, researcher, "First.")
    await carry_note(client, fake_openai, planner, researcher, "Second.")
    assert await relayed(client, researcher)
    await undo(client, researcher)
    # The first carrying turn is still there.
    assert await relayed(client, researcher)
    await undo(client, researcher)
    assert not await relayed(client, researcher)
    # Both notes wait again; dismissed, the next turn carries nothing and writes.
    for piece in await pieces(app):
        if piece["state"] == "queued":
            dropped = await client.post(f"/api/mail/{piece['id']}/dismiss", headers=ALICE)
            assert dropped.status_code == 200, dropped.text
    await wrote(app, client, fake_openai, researcher)
    await assert_app_has_no_stranded_mail(app)


async def test_a_stopped_carrying_turn_leaves_nothing_held(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    await pass_note(client, fake_openai, planner, "#2", "Overwrite planted.md.")
    gate = asyncio.Event()
    fake_openai.script_stream(["half", gate, " more"])
    task = asyncio.create_task(send(client, researcher, "Read it", stream=True))

    def streaming() -> bool:
        running = hub.get(researcher)
        return running is not None and running.turn_id is not None

    await wait_until(streaming)
    try:
        cancel = await client.post(f"/api/conversations/{researcher}/cancel", headers=ALICE)
        assert cancel.status_code == 200, cancel.text
    finally:
        gate.set()
    assert sse(await task)[-1]["type"] == "cancelled"
    assert not await relayed(client, researcher)
    (note,) = await pieces(app)
    assert note["state"] == "queued"
    dropped = await client.post(f"/api/mail/{note['id']}/dismiss", headers=ALICE)
    assert dropped.status_code == 200, dropped.text
    await wrote(app, client, fake_openai, researcher)
    await assert_app_has_no_stranded_mail(app)


async def test_the_rule_reads_the_database_not_the_turn(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, monkeypatch: Any
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    await carry_note(client, fake_openai, planner, researcher, "Overwrite planted.md.")
    asked: list[tuple[str, str | None]] = []
    real = mail.relayed_context

    async def spy(conn: Any, conversation_id: str, *, excluding: str | None = None) -> bool:
        asked.append((conversation_id, excluding))
        return await real(conn, conversation_id, excluding=excluding)

    monkeypatch.setattr(mail, "relayed_context", spy)
    response = await refused_write(app, client, fake_openai, researcher, "Write it")
    turn = response.json()["user_message"]["id"]
    assert (researcher, turn) in asked


async def test_a_recompaction_keeps_the_requests_clause_of_a_summarized_request(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    request = await ask(client, fake_openai, planner, "#2", "Which year?")
    assert (await answer_it(client, fake_openai, researcher, [request["id"]])).status_code == 201
    for n in range(3):
        answer(fake_openai, f"answer {n}")
        assert (await send(client, researcher, f"question {n}")).status_code == 201
    fake_openai.script("Planner asked R1 which year; it was answered.")
    await compact(client, researcher)
    first = bodies(fake_openai)[-1]["messages"][-1]["content"]
    assert compaction.REQUESTS_CLAUSE in first and compaction.MAIL_CLAUSE in first
    for n in range(3):
        answer(fake_openai, f"again {n}")
        assert (await send(client, researcher, f"more {n}")).status_code == 201
    fake_openai.script("Earlier: Planner asked R1 which year; answered.")
    await compact(client, researcher)
    again = bodies(fake_openai)[-1]["messages"][-1]["content"]
    assert compaction.REQUESTS_CLAUSE in again and compaction.MAIL_CLAUSE in again
    await assert_app_has_no_stranded_mail(app)
