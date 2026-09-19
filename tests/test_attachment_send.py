"""M2 send integration: linking uploads to the user message, the upstream
history shapes (inlined text fences, image content parts, plain strings
elsewhere), the pre-insert validation matrix, rollback-to-draft leaving
uploads re-sendable, conversation delete taking rows AND files, and the
metadata-only logging rule — all through the HTTP surface with the fake
upstream. The upload store itself (sniffing, caps, serving, the janitor) is
test_attachments.py's suite. M3's audit fix set adds the history-wide vision
gate with its ``images_omitted`` notice (both response shapes) and the
send-time fit re-check against the current model row.
"""

import base64
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import as_user, png_bytes, seed_model, upload_attachment
from fake_openai import FakeOpenAI
from fastapi import FastAPI

from bungalow import attachments
from bungalow.db import connect, db_path
from bungalow.routes import conversations as conversation_routes
from bungalow.upstream import CLAMP_MARGIN_TOKENS

JSON = {"Content-Type": "application/json"}
# Two enabled models: the default one is vision-capable here, the other blind.
VISION = {"endpoint_id": "ep-1", "model": "test-model"}
BLIND = {"endpoint_id": "ep-2", "model": "blind-model"}


@pytest.fixture
def fake_openai() -> FakeOpenAI:
    # Both models must be LISTED for the pre-send availability probe to pass.
    return FakeOpenAI(models=["test-model", "blind-model"])


async def seed(app: FastAPI) -> None:
    await seed_model(app, vision=True)
    await seed_model(app, endpoint_id="ep-2", model="blind-model", vision=False)


async def new_conversation(
    client: httpx.AsyncClient, uid: str = "alice", target: dict[str, str] = VISION
) -> str:
    response = await client.post("/api/conversations", json=target, headers=as_user(uid))
    assert response.status_code == 201
    return response.json()["id"]


async def send(
    client: httpx.AsyncClient,
    conversation_id: str,
    content: str,
    attachment_ids: list[str],
    *,
    uid: str = "alice",
    stream: bool = False,
) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": content, "attachment_ids": attachment_ids, "stream": stream},
        headers=as_user(uid),
    )


async def detail(client: httpx.AsyncClient, conversation_id: str, uid: str = "alice") -> Any:
    response = await client.get(f"/api/conversations/{conversation_id}", headers=as_user(uid))
    assert response.status_code == 200
    return response.json()


detail_of = detail  # for tests whose local ``detail`` is a response body


async def attachment_row(app: FastAPI, attachment_id: str) -> dict[str, Any] | None:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,))
        row = await cursor.fetchone()
        return dict(row) if row is not None else None
    finally:
        await db.close()


async def stored_path(app: FastAPI, attachment_id: str) -> Path:
    row = await attachment_row(app, attachment_id)
    assert row is not None
    return attachments.stored_file(app.state.settings.data_dir, row["stored_path"])


def sse_events(body: str) -> list[dict[str, Any]]:
    return [
        json.loads(line[len("data: ") :]) for line in body.splitlines() if line.startswith("data: ")
    ]


def sse_types(body: str) -> list[str]:
    return [event["type"] for event in sse_events(body)]


def last_messages(fake: FakeOpenAI) -> list[dict[str, Any]]:
    return fake.last_body()["messages"]


# --- upstream history shapes -------------------------------------------------


async def test_text_attachment_is_inlined_as_a_fenced_block(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    conversation_id = await new_conversation(client)
    text = "alpha\n```\nnot a fence closer\n```\nomega"
    upload = await upload_attachment(client, text.encode(), filename="notes.md")
    assert upload["kind"] == "text"

    response = await send(client, conversation_id, "Look at this", [upload["id"]])
    assert response.status_code == 201
    sent = last_messages(fake_openai)
    # A plain STRING (no images) with the block appended; the fence outgrows
    # the triple backticks inside the file, so the file cannot close it.
    expected = 'Look at this\n\n````text name="notes.md"\n' + text + "\n````"
    assert sent == [{"role": "user", "content": expected}]
    assert expected == "Look at this" + attachments.inline_text_block("notes.md", text)

    # The SendResult carries the link; the stored content is the text alone.
    result = response.json()
    assert result["user_message"]["content"] == "Look at this"
    assert result["user_message"]["attachments"] == [
        {
            "id": upload["id"],
            "kind": "text",
            "filename": "notes.md",
            "mime": "text/plain",
            "size": len(text.encode()),
            "source_id": None,
            "page": None,
        }
    ]
    assert result["assistant_message"]["attachments"] == []
    row = await attachment_row(app, upload["id"])
    assert row is not None and row["message_id"] == result["user_message"]["id"]


async def test_image_attachment_becomes_content_parts_with_a_data_url(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    conversation_id = await new_conversation(client)
    upload = await upload_attachment(client, png_bytes(), filename="pic.png")
    assert (upload["kind"], upload["mime"]) == ("image", "image/png")

    response = await send(client, conversation_id, "What is this?", [upload["id"]])
    assert response.status_code == 201
    (message,) = last_messages(fake_openai)
    assert message["role"] == "user"
    parts = message["content"]
    assert isinstance(parts, list) and len(parts) == 2
    assert parts[0] == {"type": "text", "text": "What is this?"}
    assert parts[1]["type"] == "image_url"
    url = parts[1]["image_url"]["url"]
    prefix = "data:image/png;base64,"
    assert url.startswith(prefix)
    # The data URL is the STORED (re-encoded) bytes, not the client's upload.
    assert (
        base64.b64decode(url[len(prefix) :]) == (await stored_path(app, upload["id"])).read_bytes()
    )


async def test_image_only_message_sends_no_empty_text_part(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    conversation_id = await new_conversation(client)
    upload = await upload_attachment(client, png_bytes(), filename="pic.png")
    assert (await send(client, conversation_id, "", [upload["id"]])).status_code == 201
    (message,) = last_messages(fake_openai)
    assert [part["type"] for part in message["content"]] == ["image_url"]


async def test_second_turn_resends_attachments_and_assistant_stays_a_string(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """The API is stateless: every later turn carries the earlier turn's
    attachments again, in the same shapes; assistant turns stay strings."""
    await seed(app)
    conversation_id = await new_conversation(client)
    text_upload = await upload_attachment(client, b"plain notes", filename="a.txt")
    image_upload = await upload_attachment(client, png_bytes(), filename="b.png")
    fake_openai.script_stream(["first reply"])
    response = await send(
        client, conversation_id, "turn one", [text_upload["id"], image_upload["id"]]
    )
    assert response.status_code == 201

    fake_openai.script_stream(["second reply"])
    assert (await send(client, conversation_id, "turn two", [])).status_code == 201
    sent = last_messages(fake_openai)
    assert [m["role"] for m in sent] == ["user", "assistant", "user"]
    first = sent[0]["content"]
    assert isinstance(first, list) and [p["type"] for p in first] == ["text", "image_url"]
    assert first[0]["text"] == "turn one" + attachments.inline_text_block("a.txt", "plain notes")
    assert first[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert sent[1] == {"role": "assistant", "content": "first reply"}
    assert sent[2] == {"role": "user", "content": "turn two"}


async def test_missing_stored_file_degrades_instead_of_blocking_the_conversation(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Shell cleanup removed the files behind a linked attachment: later turns
    still send — a note replaces each file, text and image alike — with a
    metadata-only warning (id, never the filename)."""
    await seed(app)
    conversation_id = await new_conversation(client)
    text_upload = await upload_attachment(client, b"gone soon", filename="lost-notes.txt")
    image_upload = await upload_attachment(client, png_bytes(), filename="lost-pic.png")
    ids = [text_upload["id"], image_upload["id"]]
    assert (await send(client, conversation_id, "turn one", ids)).status_code == 201
    for attachment_id in ids:
        (await stored_path(app, attachment_id)).unlink()

    with caplog.at_level(logging.DEBUG, logger="bungalow"):
        response = await send(client, conversation_id, "turn two", [])
    assert response.status_code == 201
    sent = last_messages(fake_openai)
    assert sent[0] == {
        "role": "user",
        "content": (
            "turn one"
            "\n\n[Attached file: lost-notes.txt — no longer available]"
            "\n\n[Attached file: lost-pic.png — no longer available]"
        ),
    }
    assert sent[2] == {"role": "user", "content": "turn two"}
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len([w for w in warnings if "unreadable" in w]) == 2
    assert not any("lost-" in w for w in warnings)


async def test_lost_image_on_an_attachment_only_turn_never_sends_an_empty_message(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An image-only turn (content "") whose file is gone must still carry
    text: engines that validate non-empty content would 400 every later turn
    of the conversation otherwise — the failure the degrade path exists to
    prevent. Skipping the image silently produced exactly that."""
    await seed(app)
    conversation_id = await new_conversation(client)
    image_upload = await upload_attachment(client, png_bytes(), filename="lost-shot.png")
    assert (await send(client, conversation_id, "", [image_upload["id"]])).status_code == 201
    (await stored_path(app, image_upload["id"])).unlink()

    with caplog.at_level(logging.DEBUG, logger="bungalow"):
        response = await send(client, conversation_id, "and now?", [])
    assert response.status_code == 201
    first = last_messages(fake_openai)[0]
    assert first["role"] == "user" and isinstance(first["content"], str)
    assert first["content"].strip() == "[Attached file: lost-shot.png — no longer available]"
    assert not any("lost-shot" in r.getMessage() for r in caplog.records)


def image_parts(messages: list[dict[str, Any]]) -> int:
    return sum(
        1
        for message in messages
        if isinstance(message["content"], list)
        for part in message["content"]
        if part["type"] == "image_url"
    )


async def set_model_row(app: FastAPI, sql: str) -> None:
    """An admin action on the pinned row, applied directly (the M3 admin UI
    is not this suite's concern): e.g. ``vision = 0`` or a smaller context."""
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(f"UPDATE model_settings SET {sql} WHERE endpoint_id = 'ep-1'")
        await db.commit()
    finally:
        await db.close()


async def test_history_images_are_omitted_once_the_row_loses_vision(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """Only the NEW uploads used to be vision-gated; historical images
    were rebuilt as image_url parts regardless, so a row that lost ``vision``
    502-ed every later send of an image-bearing conversation. Now the parts
    are omitted — a note inside that turn's text — and the send says so once
    per turn via ``notices`` (buffered) / the ``notice`` event (SSE), before
    any content. A row that keeps ``vision`` sends the parts and no notice."""
    await seed(app)
    conversation_id = await new_conversation(client)
    shot = await upload_attachment(client, png_bytes(), filename="shot.png")
    first = await send(client, conversation_id, "see this", [shot["id"]])
    assert first.status_code == 201
    assert first.json()["notices"] == []
    assert image_parts(last_messages(fake_openai)) == 1

    second = await send(client, conversation_id, "still there?", [])  # control: vision on
    assert second.status_code == 201 and second.json()["notices"] == []
    assert image_parts(last_messages(fake_openai)) == 1

    fresh = await upload_attachment(client, png_bytes(), filename="new.png")  # unlinked
    await set_model_row(app, "vision = 0")
    third = await send(client, conversation_id, "and now?", [])
    assert third.status_code == 201, third.text
    assert third.json()["notices"] == [conversation_routes.IMAGES_OMITTED_NOTICE]
    sent = last_messages(fake_openai)
    assert image_parts(sent) == 0
    assert sent[0] == {
        "role": "user",
        "content": "see this\n\n" + conversation_routes.IMAGE_OMITTED_NOTE,
    }
    assert sent[-1] == {"role": "user", "content": "and now?"}
    assert "images_omitted" in json.dumps(third.json()["notices"])

    fake_openai.script_stream(["streamed", " reply"])
    streamed = await send(client, conversation_id, "streaming too", [], stream=True)
    assert streamed.status_code == 200
    events = sse_events(streamed.text)
    types = [event["type"] for event in events]
    assert types == ["notice", "content", "content", "done"]  # once, before any content
    assert events[0] == {"type": "notice", **conversation_routes.IMAGES_OMITTED_NOTICE}
    assert image_parts(last_messages(fake_openai)) == 0
    # A NEW image (uploaded while the row still had vision) is refused at
    # send as before: 422, nothing omitted, nothing persisted.
    assert (await send(client, conversation_id, "one more", [fresh["id"]])).status_code == 422
    assert len((await detail_of(client, conversation_id))["messages"]) == 8


async def test_image_only_turn_omitted_under_no_vision_still_carries_text(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """The omitted note is the turn's only text, so an image-only turn never
    becomes the empty message some engines reject."""
    await seed(app)
    conversation_id = await new_conversation(client)
    shot = await upload_attachment(client, png_bytes(), filename="only.png")
    assert (await send(client, conversation_id, "", [shot["id"]])).status_code == 201
    await set_model_row(app, "vision = 0")
    assert (await send(client, conversation_id, "next", [])).status_code == 201
    first = last_messages(fake_openai)[0]
    assert first["content"].strip() == conversation_routes.IMAGE_OMITTED_NOTE


async def test_send_refits_the_whole_history_against_the_current_row(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """The only fit check used to run at upload, against the model
    selected THEN. A text upload accepted under a large context is refused
    at send once the row's context shrank — 422 naming the numbers, after
    the availability probe (the fake saw the /v1/models GET) and before any
    insert (no chat request, no message, the upload still unlinked)."""
    await seed_model(app, vision=True, context_length=100_000)
    await seed_model(app, endpoint_id="ep-2", model="blind-model", vision=False)
    conversation_id = await new_conversation(client)
    notes = await upload_attachment(client, b"x" * 2000, filename="notes.txt")  # ~500 tokens
    assert notes["token_estimate"] == 500

    await set_model_row(app, "context_length = 4500")  # room: 4500 - (4096 + 256) = 148
    probes_before = len(fake_openai.requests)
    response = await send(client, conversation_id, "read this", [notes["id"]])
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    reserved = 4096 + CLAMP_MARGIN_TOKENS  # M5.2: the cap plus the clamp margin
    room = 4500 - reserved
    # The typed object; the numbers the M3 prose carried are its fields.
    assert (detail["error"], detail["room"], detail["context_length"], detail["reserved"]) == (
        "context_overflow",
        room,
        4500,
        reserved,
    )
    assert detail["estimate"] > room
    probes = [r for r in fake_openai.requests[probes_before:]]
    assert [r.url.path.endswith("/v1/models") for r in probes] == [True]  # probe ran, no chat
    assert (await detail_of(client, conversation_id))["messages"] == []
    row = await attachment_row(app, notes["id"])
    assert row is not None and row["message_id"] is None

    await set_model_row(app, "context_length = 100000")  # control: fits again
    assert (await send(client, conversation_id, "read this", [notes["id"]])).status_code == 201


async def test_send_fit_check_counts_images_at_the_fixed_estimate(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """Images were never budget-checked (token_estimate was NULL). Now each
    costs IMAGE_TOKEN_ESTIMATE: two images do not fit a 1144-token room
    (1500 − (100 + 256)), one does; history images count on later turns too."""
    await seed_model(app, vision=True, context_length=1500, max_output_tokens=100)
    await seed_model(app, endpoint_id="ep-2", model="blind-model", vision=False)
    conversation_id = await new_conversation(client)
    one = await upload_attachment(client, png_bytes(), filename="one.png")
    two = await upload_attachment(client, png_bytes(), filename="two.png")
    response = await send(client, conversation_id, "both", [one["id"], two["id"]])
    assert response.status_code == 422
    # 2 x 1024 for the images plus the 4-character text ("both" // 4 = 1).
    expected = 2 * attachments.IMAGE_TOKEN_ESTIMATE + 1
    assert response.json()["detail"]["estimate"] == expected
    assert (await detail_of(client, conversation_id))["messages"] == []

    assert (await send(client, conversation_id, "just one", [one["id"]])).status_code == 201
    # The image is history now: a second image still does not fit.
    assert (await send(client, conversation_id, "another", [two["id"]])).status_code == 422
    assert (await send(client, conversation_id, "text is fine", [])).status_code == 201


async def test_a_pre_m52_long_response_field_is_ignored_at_send(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """M5.2: one cap, nothing to select — an older client's ``long_response``
    in the body is ignored (the body model does not forbid extras), the send
    goes through, and the row's cap is what the gate reserved. (Through M4
    this test pinned that the extended cap was never reserved.)"""
    await seed(app)
    conversation_id = await new_conversation(client)
    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "go long", "attachment_ids": [], "long_response": True},
        headers=as_user("alice"),
    )
    assert response.status_code == 201, response.text


# --- validation matrix -------------------------------------------------------


async def test_another_users_or_unknown_attachment_is_404_and_nothing_changes(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    bobs = await upload_attachment(client, b"bob's file", filename="bob.txt", uid="bob")
    conversation_id = await new_conversation(client)  # alice's
    requests_before = len(fake_openai.requests)

    response = await send(client, conversation_id, "borrow this", [bobs["id"]])
    assert response.status_code == 404
    # Same answer for an id that never existed: not-found and not-yours look alike.
    response = await send(client, conversation_id, "ghost", ["no-such-id"])
    assert response.status_code == 404
    response = await send(client, conversation_id, "mixed", [bobs["id"], "no-such-id"])
    assert response.status_code == 404

    assert (await detail(client, conversation_id))["messages"] == []
    row = await attachment_row(app, bobs["id"])
    assert row is not None and row["message_id"] is None
    assert len(fake_openai.requests) == requests_before  # refused before the probe


async def test_already_linked_attachment_is_404(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    conversation_id = await new_conversation(client)
    upload = await upload_attachment(client, b"once", filename="once.txt")
    first = await send(client, conversation_id, "first", [upload["id"]])
    assert first.status_code == 201

    other = await new_conversation(client)
    assert (await send(client, other, "again", [upload["id"]])).status_code == 404
    assert (await detail(client, other))["messages"] == []
    row = await attachment_row(app, upload["id"])
    assert row is not None and row["message_id"] == first.json()["user_message"]["id"]


async def test_claim_is_rechecked_inside_the_send_transaction(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route's ownership check runs on another connection, before the
    availability probe; a concurrent send could claim the id in between. The
    UPDATE's rowcount guard is what refuses then — bypass the route check to
    reach it: an already-linked id fails the send, nothing is inserted, the
    content rolls back to the draft, and the original link is untouched."""
    await seed(app)
    conversation_id = await new_conversation(client)
    upload = await upload_attachment(client, b"once", filename="once.txt")
    first = await send(client, conversation_id, "first", [upload["id"]])
    assert first.status_code == 201

    async def unchecked(db: Any, uid: str, ids: list[str]) -> list[Any]:
        cursor = await db.execute("SELECT * FROM attachments WHERE id = ?", (ids[0],))
        return [await cursor.fetchone()]

    monkeypatch.setattr(conversation_routes, "_claimable_attachments", unchecked)
    other = await new_conversation(client)
    response = await send(client, other, "again", [upload["id"]])
    monkeypatch.undo()
    assert response.status_code == 404

    other_detail = await detail(client, other)
    assert other_detail["messages"] == []
    assert other_detail["draft"] == "again"
    row = await attachment_row(app, upload["id"])
    assert row is not None and row["message_id"] == first.json()["user_message"]["id"]


async def test_claim_race_on_the_streaming_path_is_its_own_terminal_not_internal(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The streaming twin of the re-check above: a lost claim race is the
    distinct ``attachment_unavailable`` error event, logged at INFO — not the
    generic ``internal`` terminal with an ERROR record, which is for crashes.
    The rollback and the untouched original link are the same."""
    await seed(app)
    conversation_id = await new_conversation(client)
    upload = await upload_attachment(client, b"once", filename="once.txt")
    first = await send(client, conversation_id, "first", [upload["id"]])
    assert first.status_code == 201

    async def unchecked(db: Any, uid: str, ids: list[str]) -> list[Any]:
        cursor = await db.execute("SELECT * FROM attachments WHERE id = ?", (ids[0],))
        return [await cursor.fetchone()]

    monkeypatch.setattr(conversation_routes, "_claimable_attachments", unchecked)
    other = await new_conversation(client)
    with caplog.at_level(logging.INFO, logger="bungalow"):
        response = await send(client, other, "again", [upload["id"]], stream=True)
    monkeypatch.undo()
    assert response.status_code == 200
    terminal = sse_events(response.text)[-1]
    assert terminal["type"] == "error"
    assert terminal["error"] == "attachment_unavailable"
    assert terminal["detail"] == "attachment not found"
    assert terminal["draft"] == "again"
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("no longer claimable" in r.getMessage() for r in caplog.records)

    other_detail = await detail(client, other)
    assert other_detail["messages"] == [] and other_detail["draft"] == "again"
    row = await attachment_row(app, upload["id"])
    assert row is not None and row["message_id"] == first.json()["user_message"]["id"]


async def test_image_to_a_non_vision_conversation_is_422(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    # Uploaded against the vision model (the upload route gates on it too).
    image_upload = await upload_attachment(client, png_bytes(), filename="pic.png")
    conversation_id = await new_conversation(client, target=BLIND)

    response = await send(client, conversation_id, "see?", [image_upload["id"]])
    assert response.status_code == 422
    assert response.json()["detail"] == "This model can't see images"
    assert (await detail(client, conversation_id))["messages"] == []
    row = await attachment_row(app, image_upload["id"])
    assert row is not None and row["message_id"] is None

    # Text needs no capability flag: the same conversation takes a text file.
    text_upload = await upload_attachment(client, b"words", filename="w.txt", **BLIND)
    assert (await send(client, conversation_id, "read", [text_upload["id"]])).status_code == 201


async def test_more_than_eight_attachment_ids_is_422(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    conversation_id = await new_conversation(client)
    response = await send(client, conversation_id, "many", [f"id-{i}" for i in range(9)])
    assert response.status_code == 422


async def test_duplicate_attachment_ids_collapse_to_one(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    conversation_id = await new_conversation(client)
    upload = await upload_attachment(client, b"twice", filename="t.txt")
    response = await send(client, conversation_id, "dup", [upload["id"], upload["id"]])
    assert response.status_code == 201
    assert [a["id"] for a in response.json()["user_message"]["attachments"]] == [upload["id"]]


async def test_empty_content_needs_an_attachment_and_titles_from_its_filename(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    conversation_id = await new_conversation(client)
    assert (await send(client, conversation_id, "", [])).status_code == 422
    assert (await send(client, conversation_id, "   ", [])).status_code == 422

    upload = await upload_attachment(client, b"just the file", filename="quarterly report.txt")
    response = await send(client, conversation_id, "", [upload["id"]])
    assert response.status_code == 201
    assert response.json()["user_message"]["content"] == ""
    conversation = await detail(client, conversation_id)
    assert conversation["title"] == "quarterly report.txt"
    assert conversation["draft"] is None
    # Upstream saw only the inlined file — still a plain string.
    (message,) = last_messages(fake_openai)
    assert message["content"] == attachments.inline_text_block(
        "quarterly report.txt", "just the file"
    )


# --- rollback-to-draft leaves uploads re-sendable ----------------------------


async def test_failed_send_leaves_attachments_unlinked_with_files_present(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    conversation_id = await new_conversation(client)
    text_upload = await upload_attachment(client, b"keep me", filename="keep.txt")
    image_upload = await upload_attachment(client, png_bytes(), filename="keep.png")
    ids = [text_upload["id"], image_upload["id"]]

    fake_openai.fail_status = 503
    response = await send(client, conversation_id, "doomed", ids)
    assert response.status_code == 502
    assert response.json()["draft"] == "doomed"
    assert (await detail(client, conversation_id))["messages"] == []
    for attachment_id in ids:
        row = await attachment_row(app, attachment_id)
        assert row is not None and row["message_id"] is None  # SET NULL, not cascaded
        assert (await stored_path(app, attachment_id)).is_file()
        fetched = await client.get(f"/api/attachments/{attachment_id}", headers=as_user("alice"))
        assert fetched.status_code == 200

    # Recovery: the same ids send cleanly once upstream is back.
    fake_openai.fail_status = None
    response = await send(client, conversation_id, "doomed", ids)
    assert response.status_code == 201
    assert [a["id"] for a in response.json()["user_message"]["attachments"]] == ids


async def test_failed_attachment_only_send_leaves_the_draft_alone(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """No text went out, so no text comes back: the draft stays null rather
    than becoming "" — the client re-offers the unlinked uploads instead."""
    await seed(app)
    conversation_id = await new_conversation(client)
    upload = await upload_attachment(client, b"only me", filename="only.txt")
    fake_openai.fail_status = 503
    response = await send(client, conversation_id, "", [upload["id"]])
    assert response.status_code == 502
    assert response.json()["draft"] == ""
    conversation = await detail(client, conversation_id)
    assert conversation["messages"] == []
    assert conversation["draft"] is None
    row = await attachment_row(app, upload["id"])
    assert row is not None and row["message_id"] is None


async def test_streaming_send_links_and_rolls_back_the_same_way(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """stream=true is presentation-only: the link, the history shape and the
    rollback are the same generation task."""
    await seed(app)
    conversation_id = await new_conversation(client)
    upload = await upload_attachment(client, b"streamed", filename="s.txt")
    response = await send(client, conversation_id, "stream it", [upload["id"]], stream=True)
    assert response.status_code == 200
    assert sse_types(response.text)[-1] == "done"
    assert last_messages(fake_openai)[0]["content"] == "stream it" + attachments.inline_text_block(
        "s.txt", "streamed"
    )
    messages = (await detail(client, conversation_id))["messages"]
    assert [a["id"] for a in messages[0]["attachments"]] == [upload["id"]]
    assert messages[1]["attachments"] == []

    second = await upload_attachment(client, b"doomed", filename="d.txt")
    fake_openai.fail_status = 503
    response = await send(client, conversation_id, "again", [second["id"]], stream=True)
    assert response.status_code == 200  # the failure arrives as an SSE event
    assert sse_types(response.text)[-1] == "error"
    row = await attachment_row(app, second["id"])
    assert row is not None and row["message_id"] is None
    assert (await stored_path(app, second["id"])).is_file()


# --- delete takes rows and files ---------------------------------------------


async def test_delete_conversation_removes_attachment_rows_and_files(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    conversation_id = await new_conversation(client)
    first_turn = [
        await upload_attachment(client, b"one", filename="1.txt"),
        await upload_attachment(client, png_bytes(), filename="2.png"),
    ]
    ids = [u["id"] for u in first_turn]
    assert (await send(client, conversation_id, "with files", ids)).status_code == 201
    # A later turn's attachment too: the collection spans every message.
    third = await upload_attachment(client, b"three", filename="3.txt")
    assert (await send(client, conversation_id, "more", [third["id"]])).status_code == 201
    ids.append(third["id"])
    # An UNLINKED upload by the same user must survive (it belongs to no
    # conversation; the janitor is its owner).
    bystander = await upload_attachment(client, b"unsent", filename="4.txt")
    paths = [await stored_path(app, attachment_id) for attachment_id in ids]
    assert all(path.is_file() for path in paths)

    response = await client.delete(
        f"/api/conversations/{conversation_id}", headers=as_user("alice") | JSON
    )
    assert response.status_code == 204
    for attachment_id in ids:
        assert await attachment_row(app, attachment_id) is None
    assert not any(path.is_file() for path in paths)
    row = await attachment_row(app, bystander["id"])
    assert row is not None and row["message_id"] is None
    assert (await stored_path(app, bystander["id"])).is_file()


# --- detail payload ----------------------------------------------------------


async def test_detail_messages_carry_attachments_and_vision(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    conversation_id = await new_conversation(client)
    assert (await detail(client, conversation_id))["vision"] is True
    blind = await new_conversation(client, target=BLIND)
    assert (await detail(client, blind))["vision"] is False

    text_upload = await upload_attachment(client, b"abc", filename="a.txt")
    image_upload = await upload_attachment(client, png_bytes(), filename="b.png")
    ids = [text_upload["id"], image_upload["id"]]
    assert (await send(client, conversation_id, "hello", ids)).status_code == 201
    assert (await send(client, conversation_id, "plain", [])).status_code == 201

    messages = (await detail(client, conversation_id))["messages"]
    assert [len(m["attachments"]) for m in messages] == [2, 0, 0, 0]
    assert messages[0]["attachments"] == [
        {
            "id": text_upload["id"],
            "kind": "text",
            "filename": "a.txt",
            "mime": "text/plain",
            "size": 3,
            "source_id": None,
            "page": None,
        },
        {
            "id": image_upload["id"],
            "kind": "image",
            "filename": "b.png",
            "mime": "image/png",
            "size": image_upload["size"],
            "source_id": None,
            "page": None,
        },
    ]

    # The row disappearing (admin removed the model) reads as vision: false.
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("DELETE FROM model_settings WHERE endpoint_id = 'ep-1'")
        await db.commit()
    finally:
        await db.close()
    assert (await detail(client, conversation_id))["vision"] is False


# --- logging -----------------------------------------------------------------


async def test_logs_never_carry_a_filename_or_content(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await seed(app)
    conversation_id = await new_conversation(client)
    with caplog.at_level(logging.DEBUG, logger="bungalow"):
        upload = await upload_attachment(client, b"top secret body", filename="secret-plans.txt")
        assert (await send(client, conversation_id, "read it", [upload["id"]])).status_code == 201
        fake_openai.fail_status = 503
        second = await upload_attachment(client, b"more", filename="secret-plans-2.txt")
        assert (await send(client, conversation_id, "again", [second["id"]])).status_code == 502
        fake_openai.fail_status = None
        response = await client.delete(
            f"/api/conversations/{conversation_id}", headers=as_user("alice") | JSON
        )
        assert response.status_code == 204
    records = [r.getMessage() for r in caplog.records if r.name.startswith("bungalow")]
    assert records, "control: the upload path logs a metadata line"
    joined = "\n".join(records)
    for forbidden in ("secret-plans", "top secret", "read it", "again"):
        assert forbidden not in joined
