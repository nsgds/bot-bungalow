"""Turns on the send, Undo and the detail: every row carries its turn (a
user row its own id, the answer its user row's), Undo takes the whole last
turn, a returned attachment whose file or version was deleted meanwhile is
dropped and named (Undo and a Stop alike, its space freed), the claim
refuses such a row even when forged, unfinished turns are swept at startup
and at the next send's or compaction's pre-flight, the detail leaves a
running turn's rows to the stream (meter and plan included), tool rows are
clipped there and served whole by their own route, and no request carries
tools unless the chat is offered them."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from conftest import app_with, as_user, seed_model, set_project_mode
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_attachment_send import detail, send
from test_files_upload import execute, new_project, query
from test_project_attach import JSON, attach, chat, seed, upload

from bungalow import filestore, turnrun, turns
from bungalow.routes import conversations as conversation_routes
from bungalow.streamhub import Generation, hub

ALICE = as_user("alice") | JSON
BAD = (
    "SELECT COUNT(*) FROM attachments a JOIN project_file_versions v ON v.id = a.version_id"
    " WHERE a.message_id IS NULL AND (v.entry_id IS NULL OR v.hidden_at IS NOT NULL)"
)


async def sent(client: httpx.AsyncClient, conversation_id: str, content: str) -> dict[str, Any]:
    response = await send(client, conversation_id, content, [])
    assert response.status_code == 201, response.text
    return response.json()


async def rows_of(app: FastAPI, conversation_id: str) -> list[tuple[Any, ...]]:
    return await query(
        app,
        "SELECT id, role, turn_id FROM messages WHERE conversation_id = ?"
        " ORDER BY created_at, rowid",
        conversation_id,
    )


async def forge(
    app: FastAPI,
    conversation_id: str,
    message_id: str,
    role: str,
    turn_id: str | None,
    *,
    content: str = "",
    created_at: str = "9999-01-01T00:00:00",
    **columns: Any,
) -> None:
    """A row written straight to the database — a step or tool row the
    tool loop would write, or a legacy row without a turn."""
    names = ["id", "conversation_id", "role", "content", "created_at", "turn_id", *columns]
    values = [message_id, conversation_id, role, content, created_at, turn_id, *columns.values()]
    await execute(
        app,
        f"INSERT INTO messages ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
        *values,
    )


async def forge_steps(
    app: FastAPI,
    conversation_id: str,
    turn_id: str,
    *,
    n: int = 1,
    at: str = "9999-01-01",
    result: str = "file text",
) -> None:
    for step in range(n):
        calls = [{"id": f"c{step}", "name": "read_file", "arguments": '{"path": "a.md"}'}]
        await forge(
            app,
            conversation_id,
            f"step-{turn_id}-{step}",
            "assistant",
            turn_id,
            created_at=f"{at}T00:00:0{2 * step}",
            tool_calls=json.dumps(calls),
            prompt_tokens=99_999,
        )
        await forge(
            app,
            conversation_id,
            f"tool-{turn_id}-{step}",
            "tool",
            turn_id,
            content=result,
            created_at=f"{at}T00:00:0{2 * step + 1}",
            tool_call_id=f"c{step}",
            tool_name="read_file",
            tool_status="ok",
            tool_summary="Read a.md, lines 1–1 of 1",
        )


async def undo(
    client: httpx.AsyncClient, conversation_id: str, expected: dict[str, Any] | None = None
) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{conversation_id}/undo", json=expected, headers=ALICE
    )


async def wait_until(check: Callable[[], Awaitable[bool] | bool], timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        result = check()
        if isinstance(result, Awaitable):
            result = await result
        if result:
            return
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition never held")
        await asyncio.sleep(0.01)


def running_turn(conversation_id: str) -> str | None:
    generation = hub.get(conversation_id)
    return generation.turn_id if generation is not None and not generation.done else None


# --- the turn on every row ----------------------------------------------------------


def test_starts_turn_and_the_last_turn() -> None:
    assert turns.starts_turn({"id": "u", "role": "user", "turn_id": "u"})
    assert not turns.starts_turn({"id": "s", "role": "assistant", "turn_id": "u"})
    assert not turns.starts_turn({"id": "x", "role": "user", "turn_id": "u"})
    # A row the migration couldn't place starts a turn by being a user row.
    assert turns.starts_turn({"id": "l", "role": "user", "turn_id": None})
    assert not turns.starts_turn({"id": "o", "role": "assistant", "turn_id": None})
    rows = [
        {"id": "o", "role": "assistant", "turn_id": None},
        {"id": "u1", "role": "user", "turn_id": None},
        {"id": "a1", "role": "assistant", "turn_id": None},
        {"id": "u2", "role": "user", "turn_id": "u2"},
        {"id": "s2", "role": "assistant", "turn_id": "u2"},
        {"id": "t2", "role": "tool", "turn_id": "u2"},
        {"id": "a2", "role": "assistant", "turn_id": "u2"},
    ]
    assert [row["id"] for row in turns.last_turn(rows)] == ["u2", "s2", "t2", "a2"]
    assert [row["id"] for row in turns.last_turn(rows[:3])] == ["u1", "a1"]
    assert turns.last_turn(rows[:1]) == []


async def test_a_send_stamps_its_turn_on_both_rows(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await chat(client, None)
    result = await sent(client, conversation_id, "hello")
    user, reply = result["user_message"], result["assistant_message"]
    assert user["turn_id"] == user["id"]
    assert reply["turn_id"] == user["id"]
    assert (await rows_of(app, conversation_id)) == [
        (user["id"], "user", user["id"]),
        (reply["id"], "assistant", user["id"]),
    ]
    messages = (await detail(client, conversation_id))["messages"]
    assert [m["turn_id"] for m in messages] == [user["id"], user["id"]]
    for message in messages:
        assert {k: message[k] for k in ("tool_calls", "tool_call_id", "tool_name")} == {
            "tool_calls": None,
            "tool_call_id": None,
            "tool_name": None,
        }
        assert "content_chars" not in message
    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "again", "stream": True},
        headers=as_user("alice"),
    )
    done = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ][-1]
    assert done["type"] == "done" and done["steps"] == 0
    assert done["turn_id"] == (await rows_of(app, conversation_id))[-2][0]
    assert not {"finish_raw", "completion_tokens", "output_cap", "tool_calls"} & set(done)


# --- Undo on turns --------------------------------------------------------------------


async def test_undo_takes_the_whole_last_turn(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await chat(client, None)
    first = await sent(client, conversation_id, "first")
    second = await sent(client, conversation_id, "read my notes")
    turn_id = second["user_message"]["id"]
    # The steps the tool loop writes sit between the user row and the answer.
    answer = second["assistant_message"]["id"]
    await execute(
        app,
        "UPDATE messages SET created_at = '9999-01-01T00:00:09' WHERE id = ?",
        answer,
    )
    await forge_steps(app, conversation_id, turn_id, n=2)
    stale = await undo(client, conversation_id, {"user_id": turn_id, "reply_id": answer})
    assert stale.status_code == 200, stale.text
    assert stale.json()["draft"] == "read my notes"
    assert [row[0] for row in await rows_of(app, conversation_id)] == [
        first["user_message"]["id"],
        first["assistant_message"]["id"],
    ]


async def test_undo_names_the_turns_first_and_last_rows(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await chat(client, None)
    result = await sent(client, conversation_id, "read my notes")
    turn_id = result["user_message"]["id"]
    answer = result["assistant_message"]["id"]
    await execute(
        app, "UPDATE messages SET created_at = '9999-01-01T00:00:09' WHERE id = ?", answer
    )
    await forge_steps(app, conversation_id, turn_id)
    # The old pair (the user row and the row after it) no longer names the turn.
    step = f"step-{turn_id}-0"
    for body in (
        {"user_id": turn_id, "reply_id": step},
        {"user_id": turn_id},
        {"user_id": "someone-else", "reply_id": answer},
    ):
        response = await undo(client, conversation_id, body)
        assert (response.status_code, response.json()) == (409, {"detail": {"error": "stale"}})
    assert len(await rows_of(app, conversation_id)) == 4
    response = await undo(client, conversation_id, {"user_id": turn_id, "reply_id": answer})
    assert response.status_code == 200
    assert await rows_of(app, conversation_id) == []


async def test_undo_of_legacy_and_backfilled_pairs(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await chat(client, None)
    # Rows before any user row, then a legacy exchange without turn ids.
    await forge(app, conversation_id, "orphan", "assistant", None, created_at="2020-01-01T00:00:01")
    await forge(app, conversation_id, "u1", "user", None, content="old", created_at="2020-01-02")
    await forge(app, conversation_id, "a1", "assistant", None, created_at="2020-01-03")
    await forge(app, conversation_id, "a1b", "assistant", None, created_at="2020-01-04")
    # A backfilled exchange: turn ids as the migration writes them.
    await forge(app, conversation_id, "u2", "user", "u2", content="newer", created_at="2020-02-01")
    await forge(app, conversation_id, "a2", "assistant", "u2", created_at="2020-02-02")
    response = await undo(client, conversation_id, {"user_id": "u2", "reply_id": "a2"})
    assert response.status_code == 200 and response.json()["draft"] == "newer"
    # The legacy turn is positional: its user row and everything after it.
    response = await undo(client, conversation_id, {"user_id": "u1", "reply_id": "a1b"})
    assert response.status_code == 200 and response.json()["draft"] == "old\nnewer"
    assert [row[0] for row in await rows_of(app, conversation_id)] == ["orphan"]
    response = await undo(client, conversation_id)
    assert (response.status_code, response.json()) == (
        422,
        {"detail": {"error": "nothing_to_undo"}},
    )


async def test_undo_behind_the_summary_is_refused_on_turns(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await chat(client, None)
    result = await sent(client, conversation_id, "only")
    answer = result["assistant_message"]["id"]
    await execute(
        app,
        "UPDATE conversations SET summary = 's', summary_upto_message_id = ?,"
        " summary_created_at = '9999' WHERE id = ?",
        answer,
        conversation_id,
    )
    response = await undo(client, conversation_id)
    assert (response.status_code, response.json()) == (
        422,
        {"detail": {"error": "behind_summary"}},
    )


# --- dropped attachments ---------------------------------------------------------------


async def project_chat_with_sent_file(
    app: FastAPI, client: httpx.AsyncClient, data: bytes = b"pinned words", *, seeded: bool = False
) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    if not seeded:
        await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, data, "p.md")
    conversation_id = await chat(client, project_id)
    response = await attach(client, project_id, entry, {"conversation_id": conversation_id})
    assert response.status_code == 201, response.text
    row = response.json()
    response = await send(client, conversation_id, "read", [row["id"]])
    assert response.status_code == 201, response.text
    return project_id, conversation_id, entry, row


async def test_undo_drops_an_attachment_whose_file_was_deleted(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    project_id, conversation_id, entry, row = await project_chat_with_sent_file(app, client)
    ((blob,),) = await query(
        app, "SELECT blob_id FROM project_file_versions WHERE id = ?", entry["latest"]["id"]
    )
    response = await client.delete(
        f"/api/projects/{project_id}/entries/{entry['id']}", headers=ALICE
    )
    assert response.status_code == 204
    # The sent row keeps the version, detached.
    assert await query(app, "SELECT entry_id FROM project_file_versions") == [(None,)]
    response = await undo(client, conversation_id)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["attachment_ids"] == [] and body["attachments"] == []
    assert body["dropped"] == [
        {"id": row["id"], "filename": row["filename"], "why": "file_deleted"}
    ]
    assert await query(app, BAD) == [(0,)]
    assert await query(app, "SELECT COUNT(*) FROM attachments") == [(0,)]
    # Its space went in the same transaction: the version and the blob.
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions") == [(0,)]
    assert await query(app, "SELECT COUNT(*) FROM file_blobs") == [(0,)]
    assert not filestore.blob_path(app.state.settings.data_dir, blob).exists()


async def test_undo_drops_an_attachment_whose_version_was_deleted(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    project_id, conversation_id, entry, row = await project_chat_with_sent_file(app, client)
    await upload(client, project_id, b"newer words", "p.md", on_conflict="replace")
    version = entry["latest"]["id"]
    response = await client.delete(
        f"/api/projects/{project_id}/files/{entry['id']}/versions/{version}", headers=ALICE
    )
    assert response.status_code == 204
    hidden = await query(
        app, "SELECT hidden_at IS NOT NULL FROM project_file_versions WHERE id = ?", version
    )
    assert hidden == [(1,)]
    body = (await undo(client, conversation_id)).json()
    assert body["dropped"] == [
        {"id": row["id"], "filename": row["filename"], "why": "version_deleted"}
    ]
    assert body["attachment_ids"] == []
    assert await query(app, BAD) == [(0,)]
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions WHERE id = ?", version) == [
        (0,)
    ]
    # Control: an attachment whose file is untouched comes back.
    project_id, other_chat, entry, row = await project_chat_with_sent_file(
        app, client, b"kept words", seeded=True
    )
    body = (await undo(client, other_chat)).json()
    assert body["attachment_ids"] == [row["id"]] and "dropped" not in body


async def test_a_stop_drops_it_too_and_the_cancelled_event_names_it(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"pinned words", "p.md")
    conversation_id = await chat(client, project_id)
    response = await attach(client, project_id, entry, {"conversation_id": conversation_id})
    row = response.json()
    gate = asyncio.Event()
    fake_openai.script_stream(["partial", gate, "rest"])
    task = asyncio.create_task(send(client, conversation_id, "read", [row["id"]], stream=True))
    try:
        await wait_until(lambda: running_turn(conversation_id) is not None)
        response = await client.delete(
            f"/api/projects/{project_id}/entries/{entry['id']}", headers=ALICE
        )
        assert response.status_code == 204
        response = await client.post(
            f"/api/conversations/{conversation_id}/cancel", json={}, headers=ALICE
        )
        assert response.status_code == 200
    finally:
        gate.set()
    events = [
        json.loads(line[6:]) for line in (await task).text.splitlines() if line.startswith("data: ")
    ]
    assert events[-1] == {  # and no ``attachments``: its file is gone
        "type": "cancelled",
        "draft": "read",
        "steps": 0,
        "dropped_attachments": [
            {"id": row["id"], "filename": row["filename"], "why": "file_deleted"}
        ],
    }
    assert await query(app, BAD) == [(0,)]
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions") == [(0,)]


async def test_the_claim_refuses_a_row_on_a_hidden_or_detached_version(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """The state no path leaves any more, forged: an unsent row on a hidden
    version, then on a detached one — refused by the pre-flight claim and
    by the claim inside the send's transaction alike."""
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"words", "p.md")
    conversation_id = await chat(client, project_id)
    response = await attach(client, project_id, entry, {"conversation_id": conversation_id})
    row = response.json()
    version = entry["latest"]["id"]
    for forged in (
        "UPDATE project_file_versions SET hidden_at = 't' WHERE id = ?",
        "UPDATE project_file_versions SET hidden_at = NULL, entry_id = NULL WHERE id = ?",
    ):
        await execute(app, forged, version)
        response = await send(client, conversation_id, "read", [row["id"]])
        assert response.status_code == 404, response.text
        conn = await conversation_routes.connect(
            conversation_routes.db_path(app.state.settings.data_dir)
        )
        try:
            await forge(app, conversation_id, "holder", "user", "holder")
            with pytest.raises(turnrun.AttachmentUnavailable):
                await turnrun._link_attachments(
                    conn, "alice", [row["id"]], "holder", project_id
                )
            await conn.rollback()
        finally:
            await conn.close()
        await execute(app, "DELETE FROM messages WHERE id = 'holder'")
    # Control: visible again, the same row is claimed.
    await execute(
        app, "UPDATE project_file_versions SET entry_id = ? WHERE id = ?", entry["id"], version
    )
    response = await send(client, conversation_id, "read", [row["id"]])
    assert response.status_code == 201, response.text


# --- unfinished turns ---------------------------------------------------------------------


async def test_the_startup_sweep_takes_unfinished_turns_back_to_the_draft(
    tmp_path: Any, fake_openai: FakeOpenAI
) -> None:
    async with app_with(tmp_path, fake_openai) as (app, client):
        await seed_model(app)
        half = await chat(client, None)
        await forge(app, half, "u-half", "user", "u-half", content="read it", created_at="9999")
        await forge_steps(app, half, "u-half")
        finished = await chat(client, None)
        done = await sent(client, finished, "done already")
        lone = await chat(client, None)
        await forge(app, lone, "u-lone", "user", "u-lone", content="no reply")
    async with app_with(tmp_path, fake_openai) as (app, client):
        assert await rows_of(app, half) == []
        assert (await detail(client, half))["draft"] == "read it"
        assert [row[0] for row in await rows_of(app, finished)] == [
            done["user_message"]["id"],
            done["assistant_message"]["id"],
        ]
        assert await rows_of(app, lone) == [("u-lone", "user", "u-lone")]
        assert (await detail(client, lone))["draft"] is None


async def test_the_next_send_and_compaction_sweep_a_half_turn_first(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await chat(client, None)
    await sent(client, conversation_id, "first")
    await forge(app, conversation_id, "u-half", "user", "u-half", content="half", created_at="9999")
    await forge_steps(app, conversation_id, "u-half")
    result = await sent(client, conversation_id, "next")
    sent_roles = [m["role"] for m in fake_openai.last_body()["messages"]]
    assert sent_roles == ["user", "assistant", "user"]
    assert "u-half" not in [row[0] for row in await rows_of(app, conversation_id)]
    assert result["assistant_message"]["content"] == "ok"
    # The swept text stays in the composer: the send's clear leaves text that
    # is not its own, and the person is told it came back.
    assert (await detail(client, conversation_id))["draft"] == "half"
    (notice,) = [n for n in result["notices"] if n["code"] == "earlier_reply_undone"]
    assert notice == {
        "code": "earlier_reply_undone",
        "detail": "Your earlier unfinished message was put back in the composer.",
        "files": [],
    }
    # The compaction's pre-flight too.
    await forge(
        app, conversation_id, "u-half2", "user", "u-half2", content="half", created_at="9999-05"
    )
    await forge_steps(app, conversation_id, "u-half2", at="9999-06-01")
    response = await client.post(
        f"/api/conversations/{conversation_id}/compact", json={}, headers=ALICE
    )
    assert response.status_code in (202, 422), response.text
    assert "u-half2" not in [row[0] for row in await rows_of(app, conversation_id)]


async def test_a_running_turn_is_never_swept(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await chat(client, None)
    gate = asyncio.Event()
    fake_openai.script_stream(["partial", gate, "rest"])
    task = asyncio.create_task(send(client, conversation_id, "long one", []))
    try:
        await wait_until(lambda: running_turn(conversation_id) is not None)
        turn_id = running_turn(conversation_id)
        assert turn_id is not None
        await forge_steps(app, conversation_id, turn_id)
        response = await send(client, conversation_id, "another", [])
        assert response.status_code == 409
        response = await client.post(
            f"/api/conversations/{conversation_id}/compact", json={}, headers=ALICE
        )
        assert response.status_code == 409
        assert len(await rows_of(app, conversation_id)) == 3
    finally:
        gate.set()
    await task


# --- the detail during a running turn ----------------------------------------------------


async def test_the_detail_leaves_a_running_turns_rows_to_the_stream(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await chat(client, None)
    first = await sent(client, conversation_id, "first")
    before = (await detail(client, conversation_id))["context"]
    gate = asyncio.Event()
    fake_openai.script_stream(["partial", gate, "rest"])
    task = asyncio.create_task(send(client, conversation_id, "read my notes", []))
    try:
        await wait_until(lambda: running_turn(conversation_id) is not None)
        turn_id = running_turn(conversation_id)
        assert turn_id is not None
        await forge_steps(app, conversation_id, turn_id, n=2, result="x" * 40_000)
        body = await detail(client, conversation_id)
        assert body["generating"] is True
        assert [m["id"] for m in body["messages"]] == [
            first["user_message"]["id"],
            first["assistant_message"]["id"],
            turn_id,
        ]
        # The meter and the plan read the same rows: no step's count, no seam
        # on a step or tool row.
        assert body["context"]["measured"] == before["measured"]
        assert body["context"]["measured"] != 99_999
        # The running turn's user row is all it adds: not its results' 20k tokens.
        assert body["context"]["added_estimate"] < before["added_estimate"] + 100
        cutoff = (body["compact"] or {}).get("cutoff_id")
        assert cutoff is None or not cutoff.startswith(("step-", "tool-"))
    finally:
        gate.set()
    await task
    assert len((await detail(client, conversation_id))["messages"]) == 8


async def test_a_queued_send_hides_nothing_and_a_finish_between_reads_heals(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await chat(client, None)
    first = await sent(client, conversation_id, "first")
    release = asyncio.Event()

    async def parked(generation: Generation) -> None:
        await release.wait()

    # A send still waiting for its turn (queued at the gate: no user row yet).
    generation = hub.start(conversation_id, parked)
    try:
        body = await detail(client, conversation_id)
        assert body["generating"] is True
        assert [m["id"] for m in body["messages"]] == [
            first["user_message"]["id"],
            first["assistant_message"]["id"],
        ]
        # The race kept: a generation that landed between the hub read and the
        # rows read hides its answer while still saying generating...
        generation.turn_id = first["user_message"]["id"]
        body = await detail(client, conversation_id)
        assert [m["id"] for m in body["messages"]] == [first["user_message"]["id"]]
    finally:
        release.set()
    await wait_until(lambda: hub.get(conversation_id) is None)
    # ...and the reattach's 404 sends the client to a refetch that shows it.
    response = await client.get(f"/api/conversations/{conversation_id}/stream", headers=ALICE)
    assert response.status_code == 404
    assert len((await detail(client, conversation_id))["messages"]) == 2


# --- tool rows in the detail and their route -------------------------------------------------


async def test_tool_rows_are_clipped_and_served_whole_to_their_owner(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    project_id = await new_project(client)
    conversation_id = await chat(client, project_id)
    result = await sent(client, conversation_id, "read")
    turn_id = result["user_message"]["id"]
    long_text = "".join(f"line {n}\n" for n in range(1000))
    calls = [{"id": "c1", "name": "read_file", "arguments": "{}", "raw_arguments": '{"path": "a'}]
    await forge(app, conversation_id, "s1", "assistant", turn_id, tool_calls=json.dumps(calls))
    await forge(
        app,
        conversation_id,
        "t1",
        "tool",
        turn_id,
        content=long_text,
        tool_call_id="c1",
        tool_name="read_file",
        tool_status="error",
        tool_summary="Couldn't read a: not found",
    )
    messages = {m["id"]: m for m in (await detail(client, conversation_id))["messages"]}
    tool = messages["t1"]
    assert tool["content"] == long_text[:2000] and tool["content_chars"] == len(long_text)
    assert (tool["tool_call_id"], tool["tool_name"], tool["tool_status"]) == (
        "c1",
        "read_file",
        "error",
    )
    assert tool["tool_summary"] == "Couldn't read a: not found"
    assert messages["s1"]["tool_calls"] == calls
    assert "content_chars" not in messages["s1"]
    url = f"/api/conversations/{conversation_id}/messages/t1"
    response = await client.get(url, headers=ALICE)
    assert response.status_code == 200
    assert response.json() == {"id": "t1", "content": long_text}
    # Another user's chat, another chat's row, a row that isn't a tool row.
    response = await client.get(url, headers=as_user("bob"))
    assert (response.status_code, response.json()) == (404, {"detail": "conversation not found"})
    other = await chat(client, project_id)
    response = await client.get(f"/api/conversations/{other}/messages/t1", headers=ALICE)
    assert (response.status_code, response.json()) == (404, {"detail": "message not found"})
    # A step row: its calls whole (the detail clips a write call's).
    response = await client.get(f"/api/conversations/{conversation_id}/messages/s1", headers=ALICE)
    assert response.json() == {"id": "s1", "tool_calls": calls}
    # A row that is neither.
    response = await client.get(
        f"/api/conversations/{conversation_id}/messages/{turn_id}", headers=ALICE
    )
    assert response.status_code == 404
    await set_project_mode(app, False)
    response = await client.get(url, headers=ALICE)
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "project_mode_off"


# --- no tools unless offered ------------------------------------------------------------------


async def test_no_request_carries_tools_unless_the_chat_is_offered_them(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    project_id = await new_project(client)
    # A project chat whose model lacks the capability.
    await sent(client, await chat(client, project_id), "hi")
    assert "tools" not in fake_openai.last_body()
    # A Simple chat on a model that has it.
    await execute(app, "UPDATE model_settings SET tools = 1")
    await sent(client, await chat(client, None), "hi")
    assert "tools" not in fake_openai.last_body()
    assert "tool_choice" not in fake_openai.last_body()
