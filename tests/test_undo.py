"""M8.2: Undo the latest exchange — the last user message and its reply come
out, the message returns as the server-synced draft with its attachments
unlinked (re-sendable), through the same ``_return_to_draft`` a cancelled or
failed send takes. One level, never behind the compaction seam, refused while
a generation holds the conversation, owner-scoped."""

import asyncio
from typing import Any

import httpx
from conftest import as_user, seed_model, upload_attachment
from fake_openai import FakeOpenAI
from fastapi import FastAPI

from bungalow.db import connect, db_path
from bungalow.routes import conversations as conversations_module

ALICE = as_user("alice")


async def start(client: httpx.AsyncClient, uid: str = "alice") -> str:
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model"},
        headers=as_user(uid),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def send(
    client: httpx.AsyncClient, conversation_id: str, content: str, **extra: Any
) -> dict[str, Any]:
    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": content, **extra},
        headers=ALICE,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def detail(client: httpx.AsyncClient, conversation_id: str, uid: str = "alice") -> dict:
    response = await client.get(f"/api/conversations/{conversation_id}", headers=as_user(uid))
    assert response.status_code == 200, response.text
    return response.json()


async def undo(
    client: httpx.AsyncClient,
    conversation_id: str,
    uid: str = "alice",
    expected: dict[str, Any] | None = None,
) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{conversation_id}/undo",
        json=expected,
        headers=as_user(uid) | {"Content-Type": "application/json"},
    )


async def rows(app: FastAPI, sql: str, *params: Any) -> list[dict[str, Any]]:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute(sql, params)
        return [dict(row) for row in await cursor.fetchall()]
    finally:
        await db.close()


async def test_undo_after_a_reply_returns_the_message_as_the_draft(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, "first question")
    await send(client, cid, "second question")
    before = await detail(client, cid)
    assert [m["role"] for m in before["messages"]] == ["user", "assistant", "user", "assistant"]
    assert before["draft"] is None

    response = await undo(client, cid)
    assert response.status_code == 200, response.text
    assert response.json() == {"draft": "second question", "attachment_ids": [], "attachments": []}
    after = await detail(client, cid)
    assert [m["role"] for m in after["messages"]] == ["user", "assistant"]
    assert after["messages"][0]["content"] == "first question"
    assert after["draft"] == "second question"
    # The meter's measured count is the remaining reply's, by construction.
    assert after["context"]["measured"] == after["messages"][1]["prompt_tokens"]
    assert after["context"]["measured"] != before["context"]["measured"]
    # Once more: the first exchange goes too, the draft merges (newest first).
    response = await undo(client, cid)
    assert response.status_code == 200
    assert response.json()["draft"] == "first question\nsecond question"
    assert (await detail(client, cid))["messages"] == []
    # Nothing left.
    response = await undo(client, cid)
    assert response.status_code == 422
    assert response.json() == {"detail": {"error": "nothing_to_undo"}}


async def test_undo_after_an_empty_reply_and_after_a_user_row_alone(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    fake_openai.script_stream([""])  # the model returned nothing
    await send(client, cid, "hello?")
    assert [(m["role"], m["content"]) for m in (await detail(client, cid))["messages"]] == [
        ("user", "hello?"),
        ("assistant", ""),
    ]
    assert (await undo(client, cid)).json()["draft"] == "hello?"
    assert (await detail(client, cid))["messages"] == []
    # A user row with no reply at all (a generation that died without its
    # rollback — not a state the app produces, but one the route must handle).
    # As the client sends: no save first, Undo's "hello?" its last-saved draft.
    await send(client, cid, "again", draft_seen="hello?")
    replies = await rows(app, "SELECT id FROM messages WHERE role = 'assistant'")
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("DELETE FROM messages WHERE id = ?", (replies[0]["id"],))
        await db.commit()
    finally:
        await db.close()
    assert [m["role"] for m in (await detail(client, cid))["messages"]] == ["user"]
    # The successful send had cleared the earlier draft, so nothing merges.
    assert (await undo(client, cid)).json()["draft"] == "again"
    assert (await detail(client, cid))["messages"] == []


async def test_undo_returns_the_attachments_and_the_next_send_relinks_them(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    upload = await upload_attachment(client, b"a note", filename="note.txt")
    await send(client, cid, "see the file", attachment_ids=[upload["id"]])
    linked = await rows(app, "SELECT message_id FROM attachments WHERE id = ?", upload["id"])
    assert linked[0]["message_id"] is not None

    response = await undo(client, cid)
    assert response.status_code == 200
    body = response.json()
    assert (body["draft"], body["attachment_ids"]) == ("see the file", [upload["id"]])
    assert [a["filename"] for a in body["attachments"]] == ["note.txt"]
    unlinked = await rows(app, "SELECT message_id FROM attachments WHERE id = ?", upload["id"])
    assert unlinked[0]["message_id"] is None  # returned, not deleted
    assert (await detail(client, cid))["messages"] == []

    await send(client, cid, "see the file", attachment_ids=[upload["id"]])
    after = await detail(client, cid)
    assert [a["id"] for a in after["messages"][0]["attachments"]] == [upload["id"]]
    assert after["draft"] is None


async def test_undo_merges_with_a_newer_draft(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, "sent")
    response = await client.put(
        f"/api/conversations/{cid}/draft", json={"draft": "typing"}, headers=ALICE
    )
    assert response.status_code == 200, response.text
    assert (await undo(client, cid)).json()["draft"] == "sent\ntyping"
    assert (await detail(client, cid))["draft"] == "sent\ntyping"


async def test_undo_is_refused_while_a_generation_holds_the_conversation(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    fake_openai.first_chunk_delay_s = 1.0
    task = asyncio.create_task(
        client.post(
            f"/api/conversations/{cid}/messages",
            json={"content": "slow one", "stream": True},
            headers=ALICE,
        )
    )
    for _ in range(200):
        if conversations_module._in_flight(cid):
            break
        await asyncio.sleep(0.01)
    assert conversations_module._in_flight(cid)
    response = await undo(client, cid)
    assert response.status_code == 409
    assert response.json() == {"detail": {"error": "already_generating"}}
    assert (await task).status_code in (200, 201)  # the streamed send's SSE response
    # Landed: undoable now.
    assert (await undo(client, cid)).status_code == 200


async def test_undo_never_reaches_behind_the_compaction_seam(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, "one")
    await send(client, cid, "two")
    ids = [m["id"] for m in (await detail(client, cid))["messages"]]

    async def set_seam(cutoff: str | None) -> None:
        db = await connect(db_path(app.state.settings.data_dir))
        try:
            await db.execute(
                "UPDATE conversations SET summary = ?, summary_upto_message_id = ?,"
                " summary_created_at = ? WHERE id = ?",
                ("a summary" if cutoff else None, cutoff, "2026-09-17T00:00:00+00:00", cid),
            )
            await db.commit()
        finally:
            await db.close()

    # The ladder's lowest rung: the summary covers everything, the seam is the
    # last reply. Undoing it would make the summary stop applying: refused.
    await set_seam(ids[-1])
    response = await undo(client, cid)
    assert response.status_code == 422
    assert response.json() == {"detail": {"error": "behind_summary"}}
    # The seam ON the exchange's user message: equally refused (the >= boundary).
    await set_seam(ids[2])
    assert (await undo(client, cid)).json() == {"detail": {"error": "behind_summary"}}
    # Rung one: the seam is the previous reply; the last exchange is after it.
    await set_seam(ids[1])
    assert (await undo(client, cid)).status_code == 200
    after = await detail(client, cid)
    assert [m["id"] for m in after["messages"]] == ids[:2]
    assert after["summary"] is not None  # untouched: its seam is still there


async def test_undo_is_owner_scoped(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, "mine")
    response = await undo(client, cid, uid="bob")
    assert response.status_code == 404
    assert len((await detail(client, cid))["messages"]) == 2
    # The CSRF rule runs first (JSON content type like every mutation), then identity.
    assert (await client.post(f"/api/conversations/{cid}/undo", headers=ALICE)).status_code == 415
    json_only = {"Content-Type": "application/json"}
    response = await client.post(f"/api/conversations/{cid}/undo", headers=json_only)
    assert response.status_code == 401


async def test_undo_refuses_an_exchange_that_is_no_longer_the_latest(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """The client names what its dialog described; another device's send in
    between makes that stale, and nothing is removed."""
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, "one")
    first = [m["id"] for m in (await detail(client, cid))["messages"]]
    await send(client, cid, "two")  # "another device"
    response = await undo(client, cid, expected={"user_id": first[0], "reply_id": first[1]})
    assert response.status_code == 409
    assert response.json() == {"detail": {"error": "stale"}}
    assert len((await detail(client, cid))["messages"]) == 4
    # Naming the reply alone, or a user id with no reply while one exists: stale too.
    latest = [m["id"] for m in (await detail(client, cid))["messages"]][-2:]
    assert (await undo(client, cid, expected={"reply_id": first[1]})).status_code == 409
    assert (await undo(client, cid, expected={"user_id": latest[0]})).status_code == 409
    # The right pair goes through.
    response = await undo(client, cid, expected={"user_id": latest[0], "reply_id": latest[1]})
    assert response.status_code == 200
    assert len((await detail(client, cid))["messages"]) == 2


async def test_undo_resets_the_title_when_the_conversation_empties(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """The auto-title is written only from "New conversation" on the FIRST
    message; an undone first exchange must not strand a title the next send
    can never replace."""
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, "what is a quine?")
    assert (await detail(client, cid))["title"] == "what is a quine?"
    await send(client, cid, "more")
    assert (await undo(client, cid)).status_code == 200
    assert (await detail(client, cid))["title"] == "what is a quine?"  # not empty yet
    assert (await undo(client, cid)).status_code == 200
    assert (await detail(client, cid))["title"] == "New conversation"
    await send(client, cid, "second life")
    assert (await detail(client, cid))["title"] == "second life"


async def test_undo_keeps_a_typed_title_when_the_conversation_empties(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model", "title": "Quines"},
        headers=ALICE,
    )
    assert response.status_code == 201, response.text
    typed = response.json()["id"]
    await send(client, typed, "what is a quine?")
    assert (await undo(client, typed)).status_code == 200
    assert (await detail(client, typed))["title"] == "Quines"

    renamed = await start(client)
    await send(client, renamed, "what is a quine?")
    response = await client.put(
        f"/api/conversations/{renamed}", json={"title": "Renamed"}, headers=ALICE
    )
    assert response.status_code == 200
    assert (await undo(client, renamed)).status_code == 200
    assert (await detail(client, renamed))["title"] == "Renamed"


async def test_undo_returns_upload_shapes_and_restarts_the_orphan_clock(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    upload = await upload_attachment(client, b"a note", filename="note.txt")
    # Age the upload past the janitor's 24 h: undone a week later, the chip
    # must not lose its file at the next sweep.
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(
            "UPDATE attachments SET created_at = ? WHERE id = ?",
            ("2026-09-01T00:00:00+00:00", upload["id"]),
        )
        await db.commit()
    finally:
        await db.close()
    await send(client, cid, "", attachment_ids=[upload["id"]])  # attachment-only
    response = await client.put(
        f"/api/conversations/{cid}/draft", json={"draft": "typing"}, headers=ALICE
    )
    assert response.status_code == 200
    body = (await undo(client, cid)).json()
    # Attachment-only: nothing to hand back as text, the typed draft is untouched.
    assert body["draft"] == "typing"
    assert body["attachment_ids"] == [upload["id"]]
    [returned] = body["attachments"]
    assert returned["id"] == upload["id"] and returned["filename"] == "note.txt"
    assert returned["token_estimate"] == upload["token_estimate"]
    assert returned["context_length"] == upload["context_length"]
    stamped = await rows(
        app, "SELECT created_at, message_id FROM attachments WHERE id = ?", upload["id"]
    )
    assert stamped[0]["message_id"] is None
    assert stamped[0]["created_at"] > "2026-09-10"  # re-stamped now, not the upload time


async def test_a_send_that_passed_its_check_before_an_undo_refuses_to_insert(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """The pre-flight window: the send's availability probe is a network
    round trip; an Undo landing inside it removes the turns the send's
    history was assembled against. The send's task sees the moved epoch and
    hands the message back (409 conversation_changed), persisting nothing —
    in particular NOT wiping the draft Undo just returned."""
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, "first")
    fake_openai.models_delay_s = 0.6  # parks the send's availability probe
    task = asyncio.create_task(
        client.post(
            f"/api/conversations/{cid}/messages",
            json={"content": "second", "stream": False},
            headers=ALICE,
        )
    )
    await asyncio.sleep(0.15)  # inside the probe: checked, not yet registered
    assert not conversations_module._in_flight(cid)
    assert (await undo(client, cid)).status_code == 200
    response = await task
    assert response.status_code == 409, response.text
    assert response.json() == {"error": "conversation_changed", "draft": "second"}
    after = await detail(client, cid)
    assert after["messages"] == []
    assert after["draft"] == "first"  # Undo's return, not wiped by the send
