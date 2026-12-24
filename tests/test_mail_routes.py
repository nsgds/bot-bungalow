"""The mail routes: a project's recent notes (owner only, bounded, newest
first, the wire shape with each note's state as the sender's chip shows
it), a piece whole, and Don't send (a waiting note dismissed, nothing else;
no chat stamped). Another user's project or piece is the same 404 as a
missing one, and the logs carry ids, never a note's text or a title."""

import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from conftest import as_user, seed_model
from fastapi import FastAPI
from mail_fixtures import (
    app_db,
    assert_app_has_no_stranded_mail,
    carry,
    land,
    send_note,
)
from test_files_upload import new_project, query

from bungalow import mail

ALICE = as_user("alice")
JSON = {"Content-Type": "application/json"}


@pytest.fixture(autouse=True)
async def no_stranded_mail(app: FastAPI) -> AsyncIterator[None]:
    """Every scenario here ends on the invariant."""
    yield
    await assert_app_has_no_stranded_mail(app)


async def chat(client: httpx.AsyncClient, project_id: str, title: str, uid: str = "alice") -> str:
    response = await client.post(
        "/api/conversations",
        json={
            "endpoint_id": "ep-1",
            "model": "test-model",
            "project_id": project_id,
            "title": title,
        },
        headers=as_user(uid),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def garden(app: FastAPI, client: httpx.AsyncClient) -> tuple[str, str, str, str]:
    await seed_model(app)
    project = await new_project(client)
    return (
        project,
        await chat(client, project, "Planner"),
        await chat(client, project, "Researcher"),
        await chat(client, project, "Critic"),
    )


async def recent(client: httpx.AsyncClient, project: str, uid: str = "alice") -> httpx.Response:
    return await client.get(
        f"/api/projects/{project}/mail", params={"view": "recent"}, headers=as_user(uid)
    )


async def test_recent_notes_are_the_sent_ones_newest_first_with_their_states(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project, planner, researcher, critic = await garden(app, client)
    scribe = await chat(client, project, "Scribe")
    db = await app_db(app)
    try:
        read, _ = await send_note(db, planner, researcher, "read one")
        start, _ = await carry(db, researcher)
        await land(db, researcher, start)
        waiting, _ = await send_note(db, planner, researcher, "still waiting", asked=True)
        running, _ = await send_note(db, planner, critic, "its reply still runs", landing=False)
        to_deleted, _ = await send_note(db, planner, scribe, "to a chat deleted since")
        from_deleted, _ = await send_note(db, scribe, critic, "from a chat deleted since")
        start, _ = await carry(db, critic)
        await land(db, critic, start)
        await db.execute("BEGIN IMMEDIATE")
        await mail.withdraw_deleted_chats(db, "alice", [scribe])
        await db.execute("DELETE FROM conversations WHERE id = ?", (scribe,))
        await db.commit()
        dismissed, _ = await send_note(db, critic, planner, "not wanted")
    finally:
        await db.close()
    response = await client.post(f"/api/mail/{dismissed.id}/dismiss", headers=ALICE | JSON)
    assert response.status_code == 200, response.text

    response = await recent(client, project)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["view"] == "recent"
    listed = [(m["id"], m["state"], m["reason"]) for m in body["mail"]]
    assert listed == [
        (dismissed.id, "dismissed", None),
        (from_deleted.id, "read", None),
        (to_deleted.id, "withdrawn", "recipient_deleted"),
        (waiting.id, "queued", None),
        (read.id, "read", None),
    ]
    assert running.id not in {m["id"] for m in body["mail"]}
    by_id = {m["id"]: m for m in body["mail"]}
    assert by_id[waiting.id]["asked"] is True and by_id[waiting.id]["text"] == "still waiting"
    assert by_id[waiting.id]["from"] == {"id": planner, "number": 1, "title": "Planner"}
    assert by_id[waiting.id]["to"] == {"id": researcher, "number": 2, "title": "Researcher"}
    assert by_id[to_deleted.id]["to"] == {"id": None, "number": 4, "title": "Scribe"}
    assert by_id[from_deleted.id]["from"] == {"id": None, "number": 4, "title": "Scribe"}
    assert by_id[read.id]["asked"] is False and by_id[read.id]["read_at"]


async def test_recent_is_bounded_and_clips_long_text(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project, planner, researcher, _ = await garden(app, client)
    db = await app_db(app)
    try:
        long, turn = await send_note(db, planner, researcher, "y" * 3000, landing=False)
        for n in range(mail.RECENT_LIMIT + 2):
            await send_note(db, planner, researcher, f"note {n}", turn=turn, landing=False)
        await land(db, planner, turn)
    finally:
        await db.close()
    body = (await recent(client, project)).json()
    assert len(body["mail"]) == mail.RECENT_LIMIT
    numbers = [m["number"] for m in body["mail"]]
    assert numbers == sorted(numbers, reverse=True) and long.number not in numbers
    db = await app_db(app)
    try:
        await db.execute("UPDATE mail SET queued_at = 'z' WHERE id = ?", (long.id,))
        await db.commit()
    finally:
        await db.close()
    first = (await recent(client, project)).json()["mail"][0]
    assert (first["id"], len(first["text"]), first["text_chars"]) == (long.id, 2000, 3000)


async def test_recent_is_the_owners_alone(app: FastAPI, client: httpx.AsyncClient) -> None:
    project, planner, researcher, _ = await garden(app, client)
    db = await app_db(app)
    try:
        await send_note(db, planner, researcher, "alice's")
    finally:
        await db.close()
    bobs = await new_project(client, uid="bob")
    assert (await recent(client, bobs, "bob")).json() == {"view": "recent", "mail": []}
    for uid, target in (("bob", project), ("alice", bobs), ("alice", "0" * 32)):
        response = await recent(client, target, uid)
        assert (response.status_code, response.json()) == (404, {"detail": "project not found"})


@pytest.mark.parametrize("params", [{}, {"view": "everything"}, {"view": ""}])
async def test_the_list_needs_its_view(
    app: FastAPI, client: httpx.AsyncClient, params: dict[str, Any]
) -> None:
    project = await new_project(client)
    response = await client.get(f"/api/projects/{project}/mail", params=params, headers=ALICE)
    assert response.status_code == 422, response.text


async def test_dont_send_dismisses_a_waiting_note_and_stamps_nothing(
    app: FastAPI, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    _, planner, researcher, _ = await garden(app, client)
    db = await app_db(app)
    try:
        waiting, _ = await send_note(db, planner, researcher, "Secret plan body")
        carried, _ = await send_note(db, planner, researcher, "carried")
    finally:
        await db.close()
    stamps = (
        "SELECT id, updated_at FROM conversations UNION ALL SELECT id, updated_at FROM projects"
    )
    before = sorted(await query(app, stamps))
    with caplog.at_level(logging.DEBUG, logger="bungalow"):
        response = await client.post(f"/api/mail/{waiting.id}/dismiss", headers=ALICE | JSON)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "dismissed" and response.json()["closed_at"]
    assert sorted(await query(app, stamps)) == before
    records = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("bungalow"))
    assert waiting.id in records
    assert "Secret" not in records and "Planner" not in records and "Researcher" not in records

    db = await app_db(app)
    try:
        start, claimed = await carry(db, researcher)
    finally:
        await db.close()
    assert claimed == [carried.id]
    for mail_id, state in ((waiting.id, "dismissed"), (carried.id, "delivered")):
        response = await client.post(f"/api/mail/{mail_id}/dismiss", headers=ALICE | JSON)
        assert (response.status_code, response.json()) == (
            409,
            {"detail": {"error": "not_waiting", "state": state}},
        )
    assert (await query(app, "SELECT state FROM mail WHERE id = ?", carried.id)) == [("delivered",)]
    db = await app_db(app)
    try:
        await land(db, researcher, start)
    finally:
        await db.close()


async def test_dont_send_is_the_owners_alone(app: FastAPI, client: httpx.AsyncClient) -> None:
    _, planner, researcher, _ = await garden(app, client)
    db = await app_db(app)
    try:
        waiting, _ = await send_note(db, planner, researcher, "alice's")
    finally:
        await db.close()
    for uid, mail_id in (("bob", waiting.id), ("alice", "0" * 32)):
        response = await client.post(f"/api/mail/{mail_id}/dismiss", headers=as_user(uid) | JSON)
        assert (response.status_code, response.json()) == (404, {"detail": "mail not found"})
    assert (await query(app, "SELECT state FROM mail")) == [("queued",)]


async def test_a_piece_is_served_whole_to_its_owner_alone(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project, planner, researcher, _ = await garden(app, client)
    db = await app_db(app)
    try:
        long, _ = await send_note(db, planner, researcher, "z" * mail.TEXT_MAX_CHARS)
    finally:
        await db.close()
    clipped = (await recent(client, project)).json()["mail"][0]
    assert len(clipped["text"]) == mail.PREVIEW_CHARS
    response = await client.get(f"/api/mail/{long.id}", headers=ALICE)
    assert response.status_code == 200, response.text
    assert response.json() == clipped | {"text": "z" * mail.TEXT_MAX_CHARS}
    for uid, mail_id in (("bob", long.id), ("alice", "0" * 32)):
        response = await client.get(f"/api/mail/{mail_id}", headers=as_user(uid))
        assert (response.status_code, response.json()) == (404, {"detail": "mail not found"})
