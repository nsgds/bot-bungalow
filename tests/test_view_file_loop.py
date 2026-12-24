"""view_file inside a reply: its pictures stored as attachment rows on the
tool row (``origin`` tool), replayed as content parts byte for byte, notes
where they can't go (a lost capability, a flattened turn, a summary, a copy
that can't be made again), the gate weighed again with each step's
pictures, the picture room counted from what the conversation carries, the
exhausted flag against the loop guard, the per-step and per-reply caps, the
write race, and the invariant that a tool's pictures never outlive their
tool row — every message delete, the janitor, the startup check and both
claim belts — with logs that carry no path."""

import asyncio
import base64
import logging
import os
import time
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import as_admin, png_bytes
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from pdf_fixtures import simple_pdf
from test_files_upload import execute, query
from test_tool_loop import (
    ALICE,
    answer,
    bodies,
    call,
    compact,
    draft_of,
    project_chat,
    rows,
    send,
    sse,
    step,
    wait_until,
)
from test_view_file import stand_in

from bungalow import (
    attachments,
    compaction,
    copies,
    filestore,
    sendgate,
    toolloop,
    tools,
    turnrun,
)
from bungalow.db import connect, db_path
from bungalow.main import create_app
from bungalow.routes import conversations as routes
from bungalow.streamhub import hub

PICTURE_COLUMNS = (
    "id, message_id, user_uid, kind, filename, mime, size, stored_path, token_estimate,"
    " source_id, page, version_id, copy_dim, origin"
)


async def picture_chat(
    app: FastAPI, client: httpx.AsyncClient, files: dict[str, bytes] | None = None, **seed: Any
) -> tuple[str, str]:
    """A project chat on a model offered view_file."""
    project_id, conversation_id = await project_chat(
        app,
        client,
        files=files if files is not None else {"docs/report.pdf": simple_pdf(6)},
        **seed,
    )
    await execute(app, "UPDATE model_settings SET tool_pictures = 1")
    return project_id, conversation_id


async def pictures(app: FastAPI) -> list[dict[str, Any]]:
    found = await query(
        app, f"SELECT {PICTURE_COLUMNS} FROM attachments ORDER BY created_at, rowid"
    )
    keys = [column.strip() for column in PICTURE_COLUMNS.split(",")]
    return [dict(zip(keys, row, strict=True)) for row in found]


async def entry_of(app: FastAPI, name: str) -> tuple[str, str, str]:
    """(entry id, version id, blob id) of the file called ``name``."""
    ((entry, version, blob),) = await query(
        app,
        "SELECT e.id, v.id, v.blob_id FROM project_entries e"
        " JOIN project_file_versions v ON v.entry_id = e.id WHERE e.name = ?",
        name,
    )
    return entry, version, blob


def view(path: str, pages: str | None = None, call_id: str | None = None, index: int = 0) -> Any:
    arguments: dict[str, Any] = {"path": path}
    if pages is not None:
        arguments["pages"] = pages
    return call("view_file", arguments, call_id=call_id, index=index)


def tool_messages(body: dict[str, Any]) -> list[dict[str, Any]]:
    return [m for m in body["messages"] if m["role"] == "tool"]


def image_parts(message: dict[str, Any]) -> list[str]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [p["image_url"]["url"] for p in content if p.get("type") == "image_url"]


def data_url_of(path: Path) -> str:
    return f"data:{copies.mime_of(path)};base64," + base64.b64encode(path.read_bytes()).decode()


async def delete_entry(client: httpx.AsyncClient, project_id: str, entry_id: str) -> None:
    response = await client.delete(f"/api/projects/{project_id}/entries/{entry_id}", headers=ALICE)
    assert response.status_code == 204, response.text


# --- what a view stores ---------------------------------------------------------------------


async def test_a_view_stores_its_pictures_on_its_tool_row(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    data_dir = app.state.settings.data_dir
    _, conversation_id = await picture_chat(app, client)
    _, version, blob = await entry_of(app, "report.pdf")
    step(fake_openai, view("docs/report.pdf", "2-3", "v1"))
    answer(fake_openai, "seen")
    response = await send(client, conversation_id, "look")
    assert response.status_code == 201, response.text
    step_row, tool_row = response.json()["step_messages"]
    assert tool_row["tool_summary"] == "Viewed docs/report.pdf, pages 2–3 of 6"
    assert tool_row["content"] == (
        "docs/report.pdf, version 1, pages 2–3 of 6: 2 pictures follow, in order. Call"
        ' view_file with pages "4-6" to continue.'
    )
    stored = await pictures(app)
    document = stored[0]
    assert {k: document[k] for k in document if k != "id"} == {
        "message_id": tool_row["id"],
        "user_uid": "alice",
        "kind": "document",
        "filename": "docs/report.pdf",
        "mime": "application/pdf",
        "size": len(simple_pdf(6)),
        "stored_path": None,
        "token_estimate": 2 * 1024,
        "source_id": None,
        "page": None,
        "version_id": version,
        "copy_dim": 2048,
        "origin": "tool",
    }
    for row, number in zip(stored[1:], (2, 3), strict=True):
        path = copies.page_file(data_dir, blob, 2048, number)
        assert path is not None
        assert (row["kind"], row["filename"], row["page"], row["source_id"]) == (
            "image",
            f"report p{number}.png",
            number,
            document["id"],
        )
        assert (row["size"], row["mime"], row["token_estimate"]) == (
            path.stat().st_size,
            "image/png",
            1024,
        )
        assert (row["message_id"], row["origin"], row["version_id"], row["copy_dim"]) == (
            tool_row["id"],
            "tool",
            version,
            2048,
        )
    # The render learned the page count: settled, as an attach would.
    assert await query(app, "SELECT pdf_pages FROM project_file_versions") == [(6,)]
    # On the wire, the tool row carries them: in the buffered body and the detail.
    assert [a["id"] for a in tool_row["attachments"]] == [row["id"] for row in stored]
    assert tool_row["attachments"][0]["origin"] == "tool"
    assert tool_row["attachments"][0]["page_total"] == 6
    assert [a.get("page") for a in tool_row["attachments"]] == [None, 2, 3]
    assert all(a["origin"] == "tool" for a in tool_row["attachments"])
    assert step_row["attachments"] == []
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    detail_tool = next(m for m in detail["messages"] if m["role"] == "tool")
    assert detail_tool["attachments"] == tool_row["attachments"]
    served = await client.get(f"/api/attachments/{stored[1]['id']}", headers=ALICE)
    assert served.status_code == 200
    assert served.content == copies.page_file(data_dir, blob, 2048, 2).read_bytes()
    # A user's own attachment keeps its shape: no origin, no page_total.
    assert "origin" not in attachments.rows_out([{**document, "origin": None}])[0]


async def test_an_image_view_is_one_row_and_counts_at_the_models_cost(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await picture_chat(app, client, {"photo.png": png_bytes((30, 20))})
    await execute(app, "UPDATE model_settings SET picture_tokens = 3700")
    _, version, blob = await entry_of(app, "photo.png")
    step(fake_openai, view("photo.png", call_id="p1"))
    answer(fake_openai, "a small picture")
    response = await send(client, conversation_id, "look")
    assert response.status_code == 201, response.text
    (row,) = await pictures(app)
    copy = copies.image_file(app.state.settings.data_dir, blob, 2048)
    assert copy is not None
    assert (row["kind"], row["filename"], row["source_id"], row["page"]) == (
        "image",
        "photo.png",
        None,
        None,
    )
    assert (row["size"], row["token_estimate"], row["origin"], row["version_id"]) == (
        copy.stat().st_size,
        3700,
        "tool",
        version,
    )
    # The meter counts the picture at the model's cost, as the next send will.
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    await execute(app, "UPDATE model_settings SET picture_tokens = NULL")
    cheaper = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    assert detail["context"]["image_bytes"] == copy.stat().st_size
    grown = detail["context"]["measured"] or 0
    grown += detail["context"]["added_estimate"]
    shrunk = (cheaper["context"]["measured"] or 0) + cheaper["context"]["added_estimate"]
    assert grown - shrunk == 3700 - 1024


# --- replay -----------------------------------------------------------------------------------


async def test_the_replay_is_the_text_then_the_pages_in_order_the_same_every_time(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    data_dir = app.state.settings.data_dir
    _, conversation_id = await picture_chat(app, client)
    _, _, blob = await entry_of(app, "report.pdf")
    fake_openai.strict_replay = True
    step(fake_openai, view("docs/report.pdf", "3,1", "v1"))
    step(fake_openai, call("list_files", {}, call_id="l1"))
    answer(fake_openai, "seen")
    assert (await send(client, conversation_id, "look")).status_code == 201
    (_, second, third) = bodies(fake_openai)
    (message,) = tool_messages(second)
    text, *images, label = message["content"]
    assert label == {"type": "text", "text": tools.PICTURES_LABEL}
    assert text == {
        "type": "text",
        "text": "docs/report.pdf, version 1, pages 1, 3 of 6: 2 pictures follow, in order."
        ' Call view_file with pages "4-6" to continue.',
    }
    assert images == [
        {
            "type": "image_url",
            "image_url": {"url": data_url_of(copies.page_file(data_dir, blob, 2048, n))},
        }
        for n in (1, 3)
    ]
    assert tool_messages(third)[0] == message
    answer(fake_openai, "again")
    assert (await send(client, conversation_id, "and again")).status_code == 201
    assert tool_messages(bodies(fake_openai)[-1])[0] == message


async def test_the_last_step_marker_rides_the_text_part_before_the_pictures(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await picture_chat(app, client)
    await execute(
        app,
        "INSERT INTO app_settings (key, value, updated_at) VALUES ('max_tool_steps', '1', 'now')",
    )
    step(fake_openai, view("docs/report.pdf", "1", "v1"))
    answer(fake_openai, "one page")
    assert (await send(client, conversation_id, "look")).status_code == 201
    (message,) = tool_messages(bodies(fake_openai)[-1])
    text, picture, label = message["content"]
    assert text["type"] == "text" and text["text"].endswith(tools.LAST_STEP_MARKER_WRITES)
    assert picture["type"] == "image_url"
    assert label == {"type": "text", "text": tools.PICTURES_LABEL}


async def test_a_picture_that_cannot_be_made_again_is_its_own_note(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await picture_chat(app, client, {"photo.png": png_bytes((30, 20))})
    step(fake_openai, view("photo.png", call_id="p1"))
    answer(fake_openai, "seen")
    assert (await send(client, conversation_id, "look")).status_code == 201
    assert len(await pictures(app)) == 1
    for path in copies.copies_root(app.state.settings.data_dir).rglob("image-*"):
        path.unlink()

    async def cannot(*args: Any, **kwargs: Any) -> Any:
        raise OSError("no")

    monkeypatch.setattr(copies, "ensure_image", cannot)
    answer(fake_openai, "without it")
    response = await send(client, conversation_id, "again")
    assert response.status_code == 201, response.text
    (message,) = tool_messages(bodies(fake_openai)[-1])
    assert message["content"] == (
        "photo.png, version 1, a PNG image, 30x20: 1 picture follows.\n\n"
        "[photo.png couldn't be shown again: its picture couldn't be made]"
    )
    assert "no longer available" not in message["content"]
    assert response.json()["notices"] == [
        {
            "code": "attachments_missing",
            "detail": "1 picture the model viewed couldn't be sent this time: it couldn't be"
            " made again.",
        }
    ]


def test_the_missing_notice_names_attachments_and_viewed_pictures_apart() -> None:
    def detail(count: int, viewed: int = 0) -> str:
        return routes.attachments_missing_notice(count, viewed)["detail"]

    assert detail(2) == (
        "2 attachments couldn't be sent this time: their pictures couldn't be made again."
    )
    assert detail(0, 3) == (
        "3 pictures the model viewed couldn't be sent this time: they couldn't be made again."
    )
    assert detail(1, 1) == (
        "1 attachment and 1 picture the model viewed couldn't be sent this time: they couldn't"
        " be made again."
    )


# --- a capability lost ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "notice"),
    [
        ("tool_pictures = 0", None),
        ("vision = 0", "images_omitted"),
        ("tools = 0", "tools_flattened"),
    ],
)
async def test_a_lost_capability_turns_the_pictures_into_notes(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    change: str,
    notice: str | None,
) -> None:
    _, conversation_id = await picture_chat(app, client)
    step(fake_openai, view("docs/report.pdf", "2-3", "v1"))
    answer(fake_openai, "seen")
    assert (await send(client, conversation_id, "look")).status_code == 201
    await execute(app, f"UPDATE model_settings SET {change}")
    fake_openai.strict_replay = True
    answer(fake_openai, "from memory")
    response = await send(client, conversation_id, "what was on page 2?")
    assert response.status_code == 201, response.text
    request = bodies(fake_openai)[-1]
    assert not any(image_parts(m) for m in request["messages"])
    names = [d["function"]["name"] for d in request.get("tools") or []]
    assert "view_file" not in names
    # The whole turn goes as text, the pictures as a note.
    assert [m["role"] for m in request["messages"]] == ["user", "assistant", "user"]
    flattened = request["messages"][1]["content"]
    assert "[Called view_file with" in flattened
    assert flattened.endswith(
        "[pages 2–3 of docs/report.pdf were shown to the model as pictures; not re-sent]\n\nseen"
    )
    codes = [n["code"] for n in response.json()["notices"]]
    assert codes == ([notice] if notice else [])
    if notice == "images_omitted":
        assert "viewed by the model" in response.json()["notices"][0]["detail"]
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    assert detail["context"]["image_bytes"] == 0


async def test_a_view_that_showed_nothing_is_flattened_once_not_offered(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """A view_file call left in history is flattened with its turn when the
    tool is no longer offered, pictures or none; other tool turns stay."""
    _, conversation_id = await picture_chat(app, client)
    step(fake_openai, call("list_files", {}, call_id="l1"))
    answer(fake_openai, "listed")
    assert (await send(client, conversation_id, "list")).status_code == 201
    step(fake_openai, view("docs/report.pdf", "50", "v1"))
    answer(fake_openai, "past the end")
    assert (await send(client, conversation_id, "look")).status_code == 201
    assert await pictures(app) == []
    await execute(app, "UPDATE model_settings SET tool_pictures = 0")
    fake_openai.strict_replay = True
    answer(fake_openai, "fine")
    assert (await send(client, conversation_id, "and?")).status_code == 201
    request = bodies(fake_openai)[-1]
    replayed = [
        c["function"]["name"] for m in request["messages"] for c in m.get("tool_calls") or []
    ]
    assert replayed == ["list_files"]
    assert "[Called view_file with" in request["messages"][-2]["content"]
    assert request["messages"][-2]["content"].endswith("past the end")


RESEND = {
    "reasoning_shape": "none",
    "reasoning_levels": ["on"],
    "reasoning_default": "on",
    "reasoning_fragments": {"on": {}},
    "resend_reasoning": True,
}


async def test_a_turn_flattened_for_lost_pictures_is_measured_without_its_step_traces(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await picture_chat(app, client, reasoning_values=RESEND)
    fake_openai.script_stream(
        [{"reasoning_content": "T" * 40_000}, {"tool_calls": [view("docs/report.pdf", "1", "v1")]}],
        finish_reason="tool_calls",
    )
    answer(fake_openai, "seen")
    assert (await send(client, conversation_id, "look")).status_code == 201

    async def measured() -> int:
        detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
        return detail["context"]["measured"]

    base = await measured()
    await execute(app, "UPDATE model_settings SET tools = 0")
    without_tools = await measured()
    await execute(app, "UPDATE model_settings SET tools = 1, tool_pictures = 0")
    without_pictures = await measured()
    # Both replay the turn flattened, without the step's trace: they differ
    # by the tools block alone.
    reads_and_writes = tools.est_tools_tokens(tools.definitions(writes=True))
    assert without_pictures == without_tools + reads_and_writes
    assert base - without_pictures > 40_000 // 4 - reads_and_writes
    # The send's gate reads it alike: a window the trace alone would overflow.
    await execute(app, "UPDATE model_settings SET context_length = 8192, max_output_tokens = 1024")
    answer(fake_openai, "fits")
    response = await send(client, conversation_id, "and?")
    assert response.status_code == 201, response.text


async def test_a_view_call_without_pictures_offered_is_an_unknown_tool(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client, files={"a.pdf": simple_pdf(1)})
    step(fake_openai, view("a.pdf", call_id="u1"))
    answer(fake_openai, "no")
    response = await send(client, conversation_id, "look")
    assert response.status_code == 201, response.text
    tool_row = response.json()["step_messages"][1]
    assert tool_row["content"].startswith("Error: there is no tool named view_file;")
    assert await pictures(app) == []
    assert "view_file" not in str(bodies(fake_openai)[0]["tools"])


async def test_compaction_sends_notes_and_asks_for_what_was_seen(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await picture_chat(app, client)
    step(fake_openai, view("docs/report.pdf", "1", "v1"))
    answer(fake_openai, "a cover page")
    assert (await send(client, conversation_id, "look")).status_code == 201
    for n in range(2):
        answer(fake_openai, f"answer {n}")
        await send(client, conversation_id, f"question {n}")
    fake_openai.strict_replay = True
    fake_openai.script("the summary")
    await compact(client, conversation_id)
    request = bodies(fake_openai)[-1]
    assert not any(image_parts(m) for m in request["messages"])
    assert (
        "[page 1 of docs/report.pdf was shown to the model as a picture; not re-sent]"
        in (request["messages"][1]["content"])
    )
    assert request["messages"][-1]["content"] == compaction.summary_instruction(
        used_tools=True, saw_pictures=True
    )
    assert request["messages"][-1]["content"].endswith(compaction.PICTURES_CLAUSE)
    assert "what was seen in pictures" in compaction.PICTURES_CLAUSE


# --- the gate and the picture room ---------------------------------------------------------


async def test_the_gate_weighs_each_step_with_the_pictures_so_far(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = app.state.settings.data_dir
    _, conversation_id = await picture_chat(app, client)
    _, _, blob = await entry_of(app, "report.pdf")
    weights: list[int] = []
    real = sendgate.gate.acquire

    async def spy(weight: int) -> float:
        weights.append(weight)
        return await real(weight)

    monkeypatch.setattr(sendgate.gate, "acquire", spy)
    step(fake_openai, view("docs/report.pdf", "1-2", "v1"))
    step(fake_openai, view("docs/report.pdf", "3", "v2"))
    answer(fake_openai, "three pages")
    assert (await send(client, conversation_id, "look")).status_code == 201

    def size(n: int) -> int:
        page = copies.page_file(data_dir, blob, 2048, n)
        assert page is not None
        return page.stat().st_size

    # The first request carries no picture: nothing to weigh.
    assert weights == [
        sendgate.weight_of(size(1) + size(2)),
        sendgate.weight_of(size(1) + size(2) + size(3)),
    ]
    assert sendgate.gate.in_flight == 0
    # A later send weighs them too, from the rows.
    answer(fake_openai, "again")
    assert (await send(client, conversation_id, "again")).status_code == 201
    assert weights[-1] == sendgate.weight_of(size(1) + size(2) + size(3))


async def test_the_picture_room_is_what_one_send_carries_less_what_the_chat_does(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, conversation_id = await picture_chat(
        app, client, {"photo.png": png_bytes((30, 20)), "d.pdf": simple_pdf(2)}
    )
    photo, version, _ = await entry_of(app, "photo.png")
    attached = await client.post(
        f"/api/projects/{project_id}/files/{photo}/versions/{version}/attach",
        json={"conversation_id": conversation_id},
        headers=ALICE,
    )
    assert attached.status_code == 201, attached.text
    carried = attached.json()["size"]
    stand_in(monkeypatch, 10, size=1000)
    # Room for the attached picture and one page (1001 bytes), not two.
    monkeypatch.setattr(sendgate.gate, "max_image_bytes", lambda: carried + 2002)
    step(fake_openai, view("d.pdf", "1-2", "v1"))
    answer(fake_openai, "one page")
    response = await send(client, conversation_id, "look", attachment_ids=[attached.json()["id"]])
    assert response.status_code == 201, response.text
    tool_row = response.json()["step_messages"][1]
    assert tool_row["content"].endswith(
        "[Page 2 not shown: this conversation's pictures have reached what one send can carry.]"
    )
    assert [row["page"] for row in await pictures(app) if row["origin"] == "tool"] == [None, 1]
    # The next send is not refused for the pictures the tool left it.
    answer(fake_openai, "fine")
    assert (await send(client, conversation_id, "next")).status_code == 201


async def test_used_up_pictures_short_circuit_and_the_guard_names_the_budget(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await picture_chat(app, client, {"d.pdf": simple_pdf(3)})
    monkeypatch.setattr(sendgate.gate, "max_image_bytes", lambda: 0)
    ran: list[str] = []
    real = tools.run_call

    async def spy(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        ran.append(step_call.arguments)
        return await real(ctx, step_call, **kwargs)

    monkeypatch.setattr(tools, "run_call", spy)
    step(fake_openai, view("d.pdf", "1", "a1"))
    step(fake_openai, view("d.pdf", "2", "a2"))
    step(fake_openai, view("d.pdf", "1", "a3"))
    step(fake_openai, view("d.pdf", "1", "a4"))
    response = await send(client, conversation_id, "look at everything", stream=True)
    events = sse(response)
    results = [e for e in events if e["type"] == "tool_result"]
    assert [e["summary"] for e in results] == ["Not shown: no room for more pictures"] * 3
    # Only the first ran; the rest were answered without running.
    assert ran == ['{"path": "d.pdf", "pages": "1"}']
    terminal = events[-1]
    assert terminal["error"] == "loop_guard"
    assert terminal["pictures_exhausted"] == tools.BYTE_ROOM
    assert terminal["detail"] == toolloop.end_detail("loop_guard", 3, 20, pictures=tools.BYTE_ROOM)
    assert "as many as one send can carry" in terminal["detail"]
    assert await rows(app, conversation_id) == []
    # Buffered, the same.
    for n in range(3):
        step(fake_openai, view("d.pdf", "1", f"b{n}"))
    buffered = await send(client, conversation_id, "again")
    assert buffered.status_code == 422
    assert buffered.json()["pictures_exhausted"] == tools.BYTE_ROOM
    assert buffered.json()["error"] == "loop_guard"


async def test_used_up_pictures_asked_behind_failing_writes_name_the_budget_too(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await picture_chat(app, client, {"d.pdf": simple_pdf(3)})
    monkeypatch.setattr(sendgate.gate, "max_image_bytes", lambda: 0)
    for n in range(3):
        step(
            fake_openai,
            call("write_file", {"path": f"../x{n}.md", "content": "x"}, index=0, call_id=f"w{n}"),
            view("d.pdf", "1", f"v{n}", index=1),
        )
    terminal = sse(await send(client, conversation_id, "look", stream=True))[-1]
    assert (terminal["error"], terminal["pictures_exhausted"]) == ("loop_guard", tools.BYTE_ROOM)
    assert "as many as one send can carry" in terminal["detail"]


async def test_a_loop_on_another_tool_is_worded_as_before(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await picture_chat(
        app, client, {"d.pdf": simple_pdf(3), "notes/plan.md": b"plan\n"}
    )
    monkeypatch.setattr(sendgate.gate, "max_image_bytes", lambda: 0)
    step(fake_openai, view("d.pdf", "1", "a1"))
    for n in range(3):
        step(fake_openai, call("read_file", {"path": "notes/plan.md"}, call_id=f"r{n}"))
    events = sse(await send(client, conversation_id, "loop", stream=True))
    assert events[-1]["error"] == "loop_guard"
    assert "pictures_exhausted" not in events[-1]
    assert events[-1]["detail"] == toolloop.end_detail("loop_guard", 3, 20)


async def test_the_step_limit_after_the_pictures_ran_out_names_the_budget(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await picture_chat(app, client, {"d.pdf": simple_pdf(3)})
    await execute(
        app,
        "INSERT INTO app_settings (key, value, updated_at) VALUES ('max_tool_steps', '1', 'now')",
    )
    monkeypatch.setattr(sendgate.gate, "max_image_bytes", lambda: 0)
    step(fake_openai, view("d.pdf", "1", "a1"))
    step(fake_openai, view("d.pdf", "2", "a2"))
    events = sse(await send(client, conversation_id, "look", stream=True))
    assert events[-1]["error"] == "step_limit"
    assert events[-1]["pictures_exhausted"] == tools.BYTE_ROOM
    assert "kept asking to see pictures" in events[-1]["detail"]


async def test_the_step_and_reply_caps_in_the_loop(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await picture_chat(
        app, client, {"d.pdf": simple_pdf(2)}, context_length=262144, max_output_tokens=4096
    )
    stand_in(monkeypatch, 60, size=10)
    step(
        fake_openai,
        view("d.pdf", "1-8", "s1", 0),
        view("d.pdf", "9-16", "s2", 1),
        view("d.pdf", "17-24", "s3", 2),
    )
    step(fake_openai, view("d.pdf", "25-32", "s4", 0), view("d.pdf", "33-40", "s5", 1))
    step(fake_openai, view("d.pdf", "40", "s6"))
    answer(fake_openai, "done looking")
    response = await send(client, conversation_id, "look")
    assert response.status_code == 201, response.text
    tool_rows = [m for m in response.json()["step_messages"] if m["role"] == "tool"]
    assert tool_rows[2]["content"] == tools.STEP_PICTURES_TEXT
    assert tool_rows[4]["content"].startswith("d.pdf, version 1, pages 33–40 of 60")
    assert tool_rows[5]["content"] == tools.REPLY_PICTURES_TEXT
    stored = [row for row in await pictures(app) if row["kind"] == "image"]
    assert len(stored) == tools.REPLY_PICTURES_MAX


async def test_the_reply_cap_is_named_as_the_reply_s_not_the_sends(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """16 pictures, then a step whose third call meets both caps at once:
    the reply's. Later calls are told the reply's pictures are used up,
    without running, and the guard's end names the reply's limit."""
    _, conversation_id = await picture_chat(
        app, client, {"d.pdf": simple_pdf(2)}, context_length=262144, max_output_tokens=4096
    )
    stand_in(monkeypatch, 60, size=10)
    ran: list[str] = []
    real = tools.run_call

    async def spy(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        ran.append(step_call.id)
        return await real(ctx, step_call, **kwargs)

    monkeypatch.setattr(tools, "run_call", spy)
    step(fake_openai, view("d.pdf", "1-8", "a1", 0), view("d.pdf", "9-16", "a2", 1))
    step(
        fake_openai,
        view("d.pdf", "17-20", "b1", 0),
        view("d.pdf", "21-28", "b2", 1),
        view("d.pdf", "29-36", "b3", 2),
    )
    for n in range(3):
        step(fake_openai, view("d.pdf", "33-36", f"c{n}"))
    events = sse(await send(client, conversation_id, "look", stream=True))
    results = {e["call_id"]: e["summary"] for e in events if e["type"] == "tool_result"}
    assert results["c0"] == results["c1"] == "Not shown: this reply's pictures are used up"
    assert ran == ["a1", "a2", "b1", "b2", "b3"]
    replayed = {m["tool_call_id"]: m for m in tool_messages(bodies(fake_openai)[-1])}
    third = replayed["b3"]["content"][0]["text"]
    assert third.endswith(
        "[Pages 33–36 not shown: this reply has shown 32 pictures, the most one reply may.]"
    )
    assert "next step" not in third
    assert replayed["c0"]["content"] == tools.REPLY_PICTURES_TEXT
    terminal = events[-1]
    assert terminal["error"] == "loop_guard"
    assert terminal["pictures_exhausted"] == tools.REPLY_LIMIT
    assert terminal["detail"] == toolloop.end_detail(
        "loop_guard", 4, 20, pictures=tools.REPLY_LIMIT
    )
    assert "the most pictures one reply may" in terminal["detail"]
    assert "one send can carry" not in terminal["detail"]


async def test_an_out_of_room_end_after_pictures_names_them(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await picture_chat(app, client, {"d.pdf": simple_pdf(2)})
    stand_in(monkeypatch, 10, size=10)
    # An engine that refuses any request carrying a tool result as too long.
    fake_openai.max_context_tokens = 65536
    fake_openai.context_error_type = "exceed_context_size_error"
    fake_openai.count_tokens = lambda messages: (
        10**6 if any(m["role"] == "tool" for m in messages) else 10
    )
    step(fake_openai, view("d.pdf", "1-2", "v1"))
    response = await send(client, conversation_id, "look")
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["error"] == "out_of_room" and body["pictures_viewed"] is True
    assert body["detail"] == toolloop.end_detail("out_of_room", 1, 20, viewed=True)
    assert "pictures it viewed" in body["detail"]
    # A reply that viewed nothing is worded as before.
    step(fake_openai, call("list_files", {}, call_id="l1"))
    plain = (await send(client, conversation_id, "list")).json()
    assert plain["error"] == "out_of_room" and "pictures_viewed" not in plain
    assert plain["detail"] == toolloop.end_detail("out_of_room", 1, 20)


# --- the write race -----------------------------------------------------------------------


@pytest.mark.parametrize("how", ["deleted", "hidden"])
async def test_a_file_deleted_before_the_step_is_stored_is_file_gone(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    project_id, conversation_id = await picture_chat(app, client)
    entry, version, blob = await entry_of(app, "report.pdf")
    real = tools.run_call

    async def then_delete(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        result = await real(ctx, step_call, **kwargs)
        assert result.shown is not None
        if how == "deleted":
            await delete_entry(client, project_id, entry)
        else:
            await execute(
                app, "UPDATE project_file_versions SET hidden_at = 't' WHERE id = ?", version
            )
        return result

    monkeypatch.setattr(tools, "run_call", then_delete)
    step(fake_openai, view("docs/report.pdf", "1", "v1"))
    answer(fake_openai, "it went")
    response = await send(client, conversation_id, "look")
    assert response.status_code == 201, response.text
    tool_row = response.json()["step_messages"][1]
    assert tool_row["content"] == (
        "Error: docs/report.pdf is no longer available (it may have just been deleted)."
    )
    assert tool_row["tool_summary"] == "Couldn't view docs/report.pdf: no longer available"
    assert tool_row["tool_status"] == "error" and tool_row["attachments"] == []
    assert await pictures(app) == []
    if how == "deleted":
        assert await query(app, "SELECT COUNT(*) FROM project_file_versions") == [(0,)]
        assert not filestore.blob_path(app.state.settings.data_dir, blob).exists()


async def test_the_step_holds_the_write_lock_from_its_check_to_its_rows(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await picture_chat(app, client)
    _, version, _ = await entry_of(app, "report.pdf")
    outcomes: list[str] = []
    real = turnrun._version_live

    async def race(conn: aiosqlite.Connection, uid: str, version_id: str) -> bool:
        live = await real(conn, uid, version_id)
        # Another writer — a file delete — tries to get in now.
        other = await aiosqlite.connect(db_path(app.state.settings.data_dir), timeout=0.05)
        try:
            await other.execute(
                "UPDATE project_file_versions SET hidden_at = 't' WHERE id = ?", (version_id,)
            )
            await other.commit()
            outcomes.append("written")
        except aiosqlite.OperationalError as exc:
            outcomes.append(str(exc))
        finally:
            await other.close()
        return live

    monkeypatch.setattr(turnrun, "_version_live", race)
    step(fake_openai, view("docs/report.pdf", "1", "v1"))
    answer(fake_openai, "seen")
    assert (await send(client, conversation_id, "look")).status_code == 201
    assert outcomes == ["database is locked"]
    assert [row["version_id"] for row in await pictures(app)] == [version, version]


# --- the invariant: a tool's pictures never outlive their tool row ---------------------------


async def test_a_failed_reply_takes_its_pictures_and_releases_what_only_they_kept(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
) -> None:
    project_id, conversation_id = await picture_chat(app, client)
    entry, version, blob = await entry_of(app, "report.pdf")
    gate = asyncio.Event()
    step(fake_openai, view("docs/report.pdf", "1", "v1"))
    fake_openai.script_stream([gate, "never"], disconnect_after=1)
    task = asyncio.create_task(send(client, conversation_id, "look", stream=True))
    await wait_until(lambda: hub.get(conversation_id) is not None)
    await wait_until(lambda: any(e["type"] == "step" for e in hub.get(conversation_id).events))
    # The file goes while the reply runs: its version is kept, by the pictures alone.
    await delete_entry(client, project_id, entry)
    assert await query(app, "SELECT entry_id FROM project_file_versions") == [(None,)]
    gate.set()
    events = sse(await task)
    assert events[-1]["error"] == "upstream_unreachable"
    assert await pictures(app) == []
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions WHERE id = ?", version) == [
        (0,)
    ]
    assert not filestore.blob_path(app.state.settings.data_dir, blob).exists()
    assert await draft_of(app, conversation_id) == "look"


async def test_a_stop_after_a_view_leaves_no_picture_row(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await picture_chat(app, client)
    gate = asyncio.Event()
    step(fake_openai, view("docs/report.pdf", "1-2", "v1"))
    fake_openai.script_stream(["half", gate, " more"])
    task = asyncio.create_task(send(client, conversation_id, "look", stream=True))
    await wait_until(lambda: hub.get(conversation_id) is not None)
    await wait_until(lambda: any(e["type"] == "step" for e in hub.get(conversation_id).events))
    assert len(await pictures(app)) == 3
    try:
        response = await client.post(f"/api/conversations/{conversation_id}/cancel", headers=ALICE)
        assert response.status_code == 200
    finally:
        gate.set()
    assert sse(await task)[-1]["type"] == "cancelled"
    assert await pictures(app) == []
    assert await rows(app, conversation_id) == []


async def test_undo_deletes_the_pictures_before_its_own_delete(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    project_id, conversation_id = await picture_chat(app, client)
    entry, version, blob = await entry_of(app, "report.pdf")
    step(fake_openai, view("docs/report.pdf", "1", "v1"))
    answer(fake_openai, "seen")
    assert (await send(client, conversation_id, "look")).status_code == 201
    await delete_entry(client, project_id, entry)
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions") == [(1,)]
    response = await client.post(f"/api/conversations/{conversation_id}/undo", headers=ALICE)
    assert response.status_code == 200, response.text
    assert response.json()["attachment_ids"] == [] and "dropped" not in response.json()
    assert await pictures(app) == []
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions WHERE id = ?", version) == [
        (0,)
    ]
    assert not filestore.blob_path(app.state.settings.data_dir, blob).exists()


async def test_deleting_the_chat_takes_its_pictures_and_what_they_kept(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    project_id, conversation_id = await picture_chat(app, client)
    entry, version, blob = await entry_of(app, "report.pdf")
    step(fake_openai, view("docs/report.pdf", "1", "v1"))
    answer(fake_openai, "seen")
    assert (await send(client, conversation_id, "look")).status_code == 201
    # The file's delete confirm names the chat as keeping what it viewed.
    summary = await client.get(
        f"/api/projects/{project_id}/entries/{entry}/delete-summary", headers=ALICE
    )
    assert summary.status_code == 200, summary.text
    assert summary.json()["chats_keeping"] == 1
    assert summary.json()["bytes_freed"] == 0
    await delete_entry(client, project_id, entry)
    assert await query(app, "SELECT id FROM project_file_versions") == [(version,)]
    response = await client.delete(f"/api/conversations/{conversation_id}", headers=ALICE)
    assert response.status_code == 204
    assert await pictures(app) == []
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions") == [(0,)]
    assert not filestore.blob_path(app.state.settings.data_dir, blob).exists()


async def forge_unsent(app: FastAPI, version: str, *, origin: str | None = "tool") -> str:
    """An unsent row on ``version`` as no path should leave one."""
    row_id = filestore.new_id()
    await execute(
        app,
        "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
        " stored_path, token_estimate, created_at, source_id, page, version_id, copy_dim,"
        " origin) VALUES (?, NULL, 'alice', 'image', 'p.png', 'image/png', 9, NULL, 1024, ?,"
        " NULL, NULL, ?, 2048, ?)",
        row_id,
        attachments.now_iso(),
        version,
        origin,
    )
    return row_id


async def test_an_unsent_tool_picture_is_never_claimable(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    project_id, conversation_id = await picture_chat(app, client, {"photo.png": png_bytes()})
    _, version, _ = await entry_of(app, "photo.png")
    forged = await forge_unsent(app, version)
    own = await forge_unsent(app, version, origin=None)
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        with pytest.raises(turnrun.Refusal) as refused:
            await turnrun._claimable_attachments(db, "alice", [forged], project_id)
        assert (refused.value.status, refused.value.detail) == (404, "attachment not found")
        assert len(await turnrun._claimable_attachments(db, "alice", [own], project_id)) == 1
        with pytest.raises(turnrun.AttachmentUnavailable):
            await turnrun._link_attachments(db, "alice", [forged], "m", project_id)
        await db.rollback()
    finally:
        await db.close()
    response = await send(client, conversation_id, "mine now", attachment_ids=[forged])
    assert response.status_code == 404
    assert await query(app, "SELECT message_id FROM attachments WHERE id = ?", forged) == [(None,)]


async def test_the_janitor_deletes_an_unsent_tool_picture_at_once(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await picture_chat(app, client, {"photo.png": png_bytes(), "other.png": png_bytes((5, 5))})
    _, version, _ = await entry_of(app, "photo.png")
    other_entry, other_version, other_blob = await entry_of(app, "other.png")
    await wait_until(lambda: app.state.store_janitor["swept_at"] is not None)
    forged = await forge_unsent(app, version)
    own = await forge_unsent(app, version, origin=None)
    # A deleted file kept only by a forged row: released with it.
    held = await forge_unsent(app, other_version)
    await execute(
        app,
        "UPDATE project_file_versions SET entry_id = NULL, hidden_at = 't' WHERE id = ?",
        other_version,
    )
    await execute(app, "DELETE FROM project_entries WHERE id = ?", other_entry)
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        removed = await attachments.sweep_orphans(conn, app.state.settings.data_dir)
    finally:
        await conn.close()
    assert removed["count"] == 2
    # The person's own fresh upload waits out its day; the tool's went now.
    assert await query(app, "SELECT id FROM attachments") == [(own,)]
    assert {forged, held}.isdisjoint(
        {row[0] for row in await query(app, "SELECT id FROM attachments")}
    )
    assert await query(
        app, "SELECT COUNT(*) FROM project_file_versions WHERE id = ?", other_version
    ) == [(0,)]
    assert not filestore.blob_path(app.state.settings.data_dir, other_blob).exists()


async def test_the_startup_check_deletes_and_logs_any(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await picture_chat(app, client, {"secret-zq9/photo.png": png_bytes()})
    entry, version, blob = await entry_of(app, "photo.png")
    await forge_unsent(app, version)
    await forge_unsent(app, version)
    # The file was deleted meanwhile: the forged rows alone keep its version.
    await execute(
        app,
        "UPDATE project_file_versions SET entry_id = NULL, hidden_at = 't' WHERE id = ?",
        version,
    )
    await execute(app, "DELETE FROM project_entries WHERE id = ?", entry)
    caplog.set_level(logging.INFO, logger="bungalow")
    again = create_app(app.state.settings, transport=fake_openai.transport)
    async with again.router.lifespan_context(again):
        pass
    assert await query(app, "SELECT COUNT(*) FROM attachments") == [(0,)]
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions") == [(0,)]
    assert not filestore.blob_path(app.state.settings.data_dir, blob).exists()
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "startup: 2 unsent tool picture row(s) found and deleted" in warned
    assert not any("zq9" in r.getMessage() for r in caplog.records)


# --- a Stop during a render, and logs ----------------------------------------------------


@pytest.mark.parametrize("complete", [False, True], ids=["partial", "complete"])
async def test_reused_pages_are_marked_used_so_the_janitor_keeps_them(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    complete: bool,
) -> None:
    """Pages left in the cache, no row referencing them and past the
    janitor's grace: a view that reuses them marks the set used, so a sweep
    landing before the step commits keeps it."""
    data_dir = app.state.settings.data_dir
    _, conversation_id = await picture_chat(app, client)
    _, _, blob = await entry_of(app, "report.pdf")
    pages = "1-6" if complete else "1-2"
    step(fake_openai, view("docs/report.pdf", pages, "v1"))
    answer(fake_openai, "seen")
    assert (await send(client, conversation_id, "look")).status_code == 201
    undone = await client.post(f"/api/conversations/{conversation_id}/undo", headers=ALICE)
    assert undone.status_code == 200, undone.text
    assert await pictures(app) == []
    directory = copies.set_dir(data_dir, blob, 2048)
    assert (directory / "meta.json").exists() == complete
    stale = time.time() - 2 * copies.COPY_GRACE_S
    for path in (*directory.iterdir(), directory):
        os.utime(path, (stale, stale))
    real = tools.run_call

    async def then_the_janitor(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        result = await real(ctx, step_call, **kwargs)
        conn = await connect(db_path(data_dir))
        try:
            await copies.sweep(conn, data_dir, {})
        finally:
            await conn.close()
        return result

    monkeypatch.setattr(tools, "run_call", then_the_janitor)
    step(fake_openai, view("docs/report.pdf", pages, "v2"))
    answer(fake_openai, "seen again")
    assert (await send(client, conversation_id, "look again")).status_code == 201
    assert directory.is_dir()
    (message,) = tool_messages(bodies(fake_openai)[-1])
    assert len(image_parts(message)) == (6 if complete else 2)


async def test_a_stop_during_a_render_lets_it_finish_and_its_pages_are_reused(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    from bungalow import pdf

    data_dir = app.state.settings.data_dir
    _, conversation_id = await picture_chat(app, client, {"d.pdf": simple_pdf(3)})
    _, _, blob = await entry_of(app, "d.pdf")
    script = (
        "import json, sys, time\nfrom pathlib import Path\ntime.sleep(0.5)\n"
        "out = Path(sys.argv[1])\nlisted = [int(n) for n in sys.argv[2].split(',')]\n"
        "[(out / f'page-{n:04d}.png').write_bytes(b'P' * 50) for n in listed]\n"
        "print(json.dumps({'pages': listed, 'total': 3}))\n"
    )
    spawned: list[str] = []

    def argv(source: Path, out_dir: Path, *args: Any) -> list[str]:
        listed = ",".join(str(n) for n in args[4])
        spawned.append(listed)
        return [sys.executable, "-c", script, str(out_dir), listed]

    monkeypatch.setattr(pdf, "worker_argv", argv)
    step(fake_openai, view("d.pdf", "1-2", "v1"))
    task = asyncio.create_task(send(client, conversation_id, "look", stream=True))
    await wait_until(lambda: bool(spawned))
    response = await client.post(f"/api/conversations/{conversation_id}/cancel", headers=ALICE)
    assert response.status_code == 200
    assert sse(await task)[-1]["type"] == "cancelled"
    assert await rows(app, conversation_id) == []
    await wait_until(lambda: copies.page_file(data_dir, blob, 2048, 2) is not None)
    # Viewed again: the pages the Stop left rendering are used, none remade.
    step(fake_openai, view("d.pdf", "1-2", "v2"))
    answer(fake_openai, "seen")
    assert (await send(client, conversation_id, "look again")).status_code == 201
    assert spawned == ["1,2"]
    assert len(await pictures(app)) == 3


async def test_the_logs_carry_no_path(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bungalow import pdf

    secret = "zq8-folder/zq8-scan.pdf"
    _, conversation_id = await picture_chat(
        app, client, {secret: simple_pdf(2), "zq8-folder/zq8-photo.png": b"\x89PNG\r\n\x1a\n"}
    )
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="bungalow")
    step(
        fake_openai,
        view(secret, "1-2", "z1", 0),
        view("zq8-missing.pdf", "zq8", "z2", 1),
    )
    answer(fake_openai, "fine")
    assert (await send(client, conversation_id, "look")).status_code == 201
    # A render that fails, and an image that can't be decoded.
    monkeypatch.setattr(pdf, "worker_argv", lambda *a: ["sh", "-c", "exit 3"])
    await execute(
        app,
        "UPDATE project_file_versions SET reader = 'image', format = 'PNG'"
        " WHERE entry_id = (SELECT id FROM project_entries WHERE name = 'zq8-photo.png')",
    )
    step(
        fake_openai,
        view(secret, "2", "z3", 0),
        view("zq8-folder/zq8-photo.png", None, "z4", 1),
    )
    answer(fake_openai, "fine")
    for path in copies.copies_root(app.state.settings.data_dir).rglob("page-0002.*"):
        path.unlink()
    assert (await send(client, conversation_id, "again")).status_code == 201
    records = [r for r in caplog.records if not r.name.startswith("aiosqlite")]
    assert any("view_file pages not made" in r.getMessage() for r in records)
    assert any("view_file image not made" in r.getMessage() for r in records)
    for record in records:
        text = record.getMessage() + (record.exc_text or "")
        assert "zq8" not in text.lower(), (record.name, text)
    steps = [r.getMessage() for r in records if r.getMessage().startswith("tool step ")]
    assert any(
        "names=view_file,view_file" in line
        and "outcomes=ok,error:bad_arguments" in line
        and "pictures=2" in line
        for line in steps
    )


async def test_the_admin_page_limit_does_not_apply_to_viewing(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = await client.put(
        "/api/admin/settings", json={"pdf_max_pages": 4}, headers=as_admin()
    )
    assert response.status_code == 200, response.text
    _, conversation_id = await picture_chat(app, client, {"d.pdf": simple_pdf(3)})
    stand_in(monkeypatch, 300)
    step(fake_openai, view("d.pdf", "250-252", "v1"))
    answer(fake_openai, "deep in")
    response = await send(client, conversation_id, "look")
    assert response.status_code == 201, response.text
    assert response.json()["step_messages"][1]["tool_summary"] == (
        "Viewed d.pdf, pages 250–252 of 300"
    )


async def test_one_calls_pictures_are_spent_before_the_next_call_is_sized(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await picture_chat(
        app, client, {"d.pdf": simple_pdf(2)}, context_length=14000, max_output_tokens=1024
    )
    stand_in(monkeypatch, 40, size=10)
    step(fake_openai, view("d.pdf", "1-8", "w1", 0), view("d.pdf", "9-16", "w2", 1))
    answer(fake_openai, "enough")
    response = await send(client, conversation_id, "look")
    assert response.status_code == 201, response.text
    first, second = [m for m in response.json()["step_messages"] if m["role"] == "tool"]
    shown = [row["page"] for row in await pictures(app) if row["kind"] == "image"]
    firsts = [page for page in shown if page <= 8]
    seconds = [page for page in shown if page > 8]
    # Each got what was left after the calls before it: the second fewer
    # than it asked, as the first's pictures were spent.
    assert 0 < len(firsts) < 8 and 0 < len(seconds) < 8
    assert "fit this conversation" in first["content"]
    assert "fit this conversation" in second["content"]
    assert (len(firsts) + len(seconds)) * 1024 < 14000 - 1024


async def test_each_steps_room_counts_pictures_as_the_next_request_does(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The engine counts a picture at 270, the next request's check at the
    model's 1,024: each step's room follows the check, so fewer pages show
    and the reply lands, never out of room after the renders."""
    _, conversation_id = await picture_chat(
        app, client, {"d.pdf": simple_pdf(2)}, context_length=36000, max_output_tokens=4096
    )
    stand_in(monkeypatch, 60, size=10)
    fake_openai.picture_tokens = 270
    for first in (1, 9, 17, 25):
        step(fake_openai, view("d.pdf", f"{first}-{first + 7}", f"v{first}"))
    answer(fake_openai, "looked")
    response = await send(client, conversation_id, "look")
    assert response.status_code == 201, response.text
    shown = [row["page"] for row in await pictures(app) if row["kind"] == "image"]
    assert 16 < len(shown) < 32
    tool_rows = [m for m in response.json()["step_messages"] if m["role"] == "tool"]
    assert any("fit this conversation" in row["content"] for row in tool_rows)


async def test_carried_pictures_count_in_the_room_as_the_next_request_does(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await picture_chat(
        app, client, {"d.pdf": simple_pdf(2)}, context_length=36000, max_output_tokens=4096
    )
    stand_in(monkeypatch, 60, size=10)
    fake_openai.picture_tokens = 270
    step(fake_openai, view("d.pdf", "1-8", "a1", 0), view("d.pdf", "9-16", "a2", 1))
    answer(fake_openai, "first look")
    assert (await send(client, conversation_id, "look")).status_code == 201
    step(fake_openai, view("d.pdf", "17-24", "b1", 0), view("d.pdf", "25-32", "b2", 1))
    answer(fake_openai, "second look")
    response = await send(client, conversation_id, "look further")
    assert response.status_code == 201, response.text
    tool_rows = [m for m in response.json()["step_messages"] if m["role"] == "tool"]
    assert any("fit this conversation" in row["content"] for row in tool_rows)
    shown = [row["page"] for row in await pictures(app) if row["kind"] == "image"]
    assert 16 < len(shown) < 32


@pytest.mark.parametrize("end", ["loop_guard", "step_limit"])
async def test_an_early_end_after_a_view_takes_its_pictures(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, end: str
) -> None:
    _, conversation_id = await picture_chat(
        app, client, {"d.pdf": simple_pdf(2), "notes/plan.md": b"plan\n"}
    )
    if end == "step_limit":
        await execute(
            app,
            "INSERT INTO app_settings (key, value, updated_at)"
            " VALUES ('max_tool_steps', '1', 'now')",
        )
        step(fake_openai, view("d.pdf", "1", "e1"))
        step(fake_openai, call("list_files", {}, call_id="e2"))
    else:
        step(fake_openai, view("d.pdf", "1", "e1"))
        for n in range(3):
            step(fake_openai, call("list_files", {}, call_id=f"e{n + 2}"))
    response = await send(client, conversation_id, "look")
    assert response.status_code == 422
    assert response.json()["error"] == end
    assert "pictures_exhausted" not in response.json()
    assert await pictures(app) == []
    assert await rows(app, conversation_id) == []


async def test_the_sweep_of_a_half_turn_takes_its_pictures(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    from bungalow import turns

    _, conversation_id = await picture_chat(app, client)
    step(fake_openai, view("docs/report.pdf", "1", "v1"))
    answer(fake_openai, "seen")
    assert (await send(client, conversation_id, "look")).status_code == 201
    # A hard kill before the answer landed: the last row is the tool row.
    await execute(
        app,
        "DELETE FROM messages WHERE role = 'assistant' AND tool_calls IS NULL"
        " AND conversation_id = ?",
        conversation_id,
    )
    assert len(await pictures(app)) == 2
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        assert (await turns.sweep_unfinished(conn, app.state.settings.data_dir)).count == 1
    finally:
        await conn.close()
    assert await pictures(app) == []
    assert await draft_of(app, conversation_id) == "look"


async def test_pictures_not_sent_are_one_note_in_the_tool_message(tmp_path: Path) -> None:
    """The replay's own belt: a tool row whose pictures don't go (a flattened
    turn is the usual way) carries one note, never a picture."""
    row = {"tool_call_id": "c1", "tool_name": "view_file", "content": "d.pdf, pages 1–2."}
    shown = [
        {"id": "doc", "kind": "document", "filename": "d.pdf", "source_id": None, "page": None},
        {"id": "p1", "kind": "image", "filename": "d p1.png", "source_id": "doc", "page": 1},
        {"id": "p2", "kind": "image", "filename": "d p2.png", "source_id": "doc", "page": 2},
    ]
    message = await turnrun._tool_message(row, shown, tmp_path, pictures=False, estimate_only=False)
    assert message == {
        "role": "tool",
        "tool_call_id": "c1",
        "name": "view_file",
        "content": "d.pdf, pages 1–2.\n\n"
        "[pages 1–2 of d.pdf were shown to the model as pictures; not re-sent]",
    }
    image = [{"id": "i", "kind": "image", "filename": "p.png", "source_id": None, "page": None}]
    alone = await turnrun._tool_message(row, image, tmp_path, pictures=False, estimate_only=False)
    assert alone["content"].endswith("[p.png was shown to the model as a picture; not re-sent]")
