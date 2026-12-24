"""M17 F1: a text file edited by hand (``PUT /api/projects/{pid}/files/{fid}/text``).
The bytes keep the file's encoding, BOM byte order and whole-file majority line
ending; the text is normalised as a textarea's value is and nothing more; the
base must still be the latest; the refusals store nothing; the version is the
person's own (``hand_edited``) for Undo, the unseen marks and a model's write."""

import codecs
import logging
from typing import Any

import httpx
import pytest
from conftest import as_user, set_project_mode
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_files_seen import marks, seen
from test_files_upload import (
    assert_consistent,
    blob_files,
    disk,
    new_project,
    part_files,
    put_file,
    put_limits,
    query,
)
from test_revert import setup, tool_write
from test_tool_loop import PLAN, answer, call, project_chat, rows, send, sse, step
from test_write_loop import after_runner, file_of, tool_rows
from test_write_undo import file_changes, written_turn

from bungalow import filestore, security
from bungalow.routes import files as files_routes

MIB = 1024 * 1024
JSON = {"Content-Type": "application/json"}


async def uploaded(
    client: httpx.AsyncClient, project_id: str, data: bytes, name: str = "notes.txt"
) -> str:
    response = await put_file(client, project_id, data, name, on_conflict="replace")
    assert response.status_code in (200, 201), response.text
    return response.json()["entry"]["id"]


async def latest_id(client: httpx.AsyncClient, project_id: str, file_id: str) -> str:
    response = await client.get(
        f"/api/projects/{project_id}/files/{file_id}", headers=as_user("alice")
    )
    assert response.status_code == 200, response.text
    return response.json()["entry"]["latest"]["id"]


async def edit(
    client: httpx.AsyncClient,
    project_id: str,
    file_id: str,
    text: str,
    base: str | None = None,
    uid: str = "alice",
) -> httpx.Response:
    if base is None:
        base = await latest_id(client, project_id, file_id)
    return await client.put(
        f"/api/projects/{project_id}/files/{file_id}/text",
        json={"text": text, "base_version_id": base},
        headers=as_user(uid) | JSON,
    )


async def stored(app: FastAPI, file_id: str) -> bytes:
    ((blob_id,),) = await query(
        app,
        "SELECT blob_id FROM project_file_versions WHERE entry_id = ? AND hidden_at IS NULL"
        " ORDER BY number DESC LIMIT 1",
        file_id,
    )
    return filestore.blob_path(app.state.settings.data_dir, blob_id).read_bytes()


async def history(app: FastAPI, file_id: str) -> list[tuple[Any, ...]]:
    return await query(
        app,
        "SELECT number, action, reader, text_encoding FROM project_file_versions"
        " WHERE entry_id = ? ORDER BY number",
        file_id,
    )


async def project_with(
    client: httpx.AsyncClient, data: bytes, name: str = "notes.txt"
) -> tuple[str, str]:
    project_id = await new_project(client)
    return project_id, await uploaded(client, project_id, data, name)


def utf16(text: str, order: str) -> bytes:
    bom = codecs.BOM_UTF16_LE if order == "le" else codecs.BOM_UTF16_BE
    return bom + text.encode(f"utf-16-{order}")


# --- the bytes ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("base", "text", "expected", "encoding"),
    [
        (b"one\ntwo\n", "one\nTWO\n", b"one\nTWO\n", "utf-8"),
        (b"one\r\ntwo\r\n", "one\nTWO\n", b"one\r\nTWO\r\n", "utf-8"),
        (codecs.BOM_UTF8 + b"one\n", "uno\n", codecs.BOM_UTF8 + b"uno\n", "utf-8-bom"),
        (utf16("one\r\ntwo\r\n", "le"), "one\nTWO\n", utf16("one\r\nTWO\r\n", "le"), "utf-16"),
        (utf16("one\ntwo\n", "be"), "one\nTWO\n", utf16("one\nTWO\n", "be"), "utf-16"),
        (
            codecs.BOM_UTF32_LE + "one\n".encode("utf-32-le"),
            "uno\n",
            codecs.BOM_UTF32_LE + "uno\n".encode("utf-32-le"),
            "utf-32",
        ),
    ],
)
async def test_an_edit_keeps_the_encoding_bom_and_line_ending(
    app: FastAPI, client: httpx.AsyncClient, base: bytes, text: str, expected: bytes, encoding: str
) -> None:
    project_id, file_id = await project_with(client, base)
    assert (await history(app, file_id))[0][3] == encoding
    response = await edit(client, project_id, file_id, text)
    assert response.status_code == 201, response.text
    assert response.json()["outcome"] == "edited"
    assert response.json()["entry"]["latest"]["action"] == "hand_edited"
    chars = len(expected.decode(filestore.TEXT_CODECS[encoding]))
    assert response.json()["entry"]["latest"]["text_chars"] == chars
    assert await stored(app, file_id) == expected
    assert await history(app, file_id) == [
        (1, "uploaded", "text", encoding),
        (2, "hand_edited", "text", encoding),
    ]
    await assert_consistent(app)


async def test_the_line_ending_is_the_whole_files_majority_not_its_heads(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    head = b"x\n" * (40 * 1024)
    tail = b"y\r\n" * (50 * 1024)
    project_id, file_id = await project_with(client, head + tail)
    text = (head + tail).decode().replace("\r\n", "\n") + "z\n"
    response = await edit(client, project_id, file_id, text)
    assert response.status_code == 201, response.text
    data = await stored(app, file_id)
    assert data.count(b"\r\n") == data.count(b"\n")
    assert data.endswith(b"y\r\nz\r\n")


async def test_text_is_normalised_as_a_textarea_does_and_no_further(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, file_id = await project_with(client, b"start\n")
    composed = "café café ﬁ"
    response = await edit(client, project_id, file_id, "\na\rb\r\nc " + composed + "\n")
    assert response.status_code == 201, response.text
    assert await stored(app, file_id) == ("\na\nb\nc " + composed + "\n").encode()


async def test_equal_bytes_store_nothing(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id, file_id = await project_with(client, b"one\r\ntwo\r\n")
    blobs = blob_files(app)
    response = await edit(client, project_id, file_id, "one\ntwo\n")
    assert response.status_code == 200, response.text
    assert response.json()["outcome"] == "unchanged"
    assert len(await history(app, file_id)) == 1
    assert blob_files(app) == blobs
    await assert_consistent(app)


async def test_text_that_starts_like_a_pdf_stays_text(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, file_id = await project_with(client, b"plain\n")
    assert (await edit(client, project_id, file_id, "%PDF-1.4 not really\n")).status_code == 201
    assert (await history(app, file_id))[-1][1:3] == ("hand_edited", "text")


async def test_bytes_the_person_already_has_are_shared(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, file_id = await project_with(client, b"mine\n")
    await uploaded(client, project_id, b"other\n", "other.txt")
    blobs = blob_files(app)
    assert (await edit(client, project_id, file_id, "other\n")).status_code == 201
    assert blob_files(app) == blobs
    await assert_consistent(app)


# --- the base ---------------------------------------------------------------------------


async def test_a_moved_base_is_changed_since_with_the_file_as_it_is_now(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, file_id = await project_with(client, b"v1\n")
    base = await latest_id(client, project_id, file_id)
    await uploaded(client, project_id, b"v2\n")
    response = await edit(client, project_id, file_id, "mine\n", base=base)
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "changed_since"
    assert detail["entry"]["latest"]["number"] == 2
    assert await stored(app, file_id) == b"v2\n"
    await assert_consistent(app)


async def test_overwrite_onto_a_latest_with_old_mac_breaks_is_refused(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, file_id = await project_with(client, b"v1\n")
    base = await latest_id(client, project_id, file_id)
    await uploaded(client, project_id, b"old\rmac\r")
    response = await edit(client, project_id, file_id, "mine\n", base=base)
    assert response.status_code == 409, response.text
    latest = response.json()["detail"]["entry"]["latest"]["id"]
    response = await edit(client, project_id, file_id, "mine\n", base=latest)
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error"] == "bare_cr"
    assert len(await history(app, file_id)) == 2
    assert await stored(app, file_id) == b"old\rmac\r"
    await assert_consistent(app)


async def test_a_change_landing_while_the_bytes_are_placed_is_changed_since(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id, file_id = await project_with(client, b"v1\n")
    real = files_routes._edit_rows

    async def someone_else(*args: Any) -> Any:
        await uploaded(client, project_id, b"theirs\n")
        return await real(*args)

    monkeypatch.setattr(files_routes, "_edit_rows", someone_else)
    response = await edit(client, project_id, file_id, "mine\n")
    assert response.status_code == 409, response.text
    assert await stored(app, file_id) == b"theirs\n"
    assert [row[1] for row in await history(app, file_id)] == ["uploaded", "replaced"]
    await assert_consistent(app)


# --- refusals ---------------------------------------------------------------------------


async def refused(
    app: FastAPI, response: httpx.Response, status: int, error: str | None, file_id: str
) -> None:
    assert response.status_code == status, response.text
    if error is not None:
        assert response.json()["detail"]["error"] == error
    assert len(await history(app, file_id)) == 1
    await assert_consistent(app)


async def test_what_cannot_be_edited_is_refused_and_stores_nothing(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, file_id = await project_with(client, b"old\rmac\r")
    await refused(app, await edit(client, project_id, file_id, "x\n"), 422, "bare_cr", file_id)

    _, big = await project_with(client, b"a" * (MIB + 1), "big.txt")
    response = await edit(client, _, big, "x\n")
    await refused(app, response, 422, "too_large", big)

    project_id, small = await project_with(client, b"small\n", "small.txt")
    for text, error in (("a" * (MIB + 1), "too_large"), ("nul\x00", "bad_text")):
        await refused(app, await edit(client, project_id, small, text), 422, error, small)

    response = await client.put(
        f"/api/projects/{project_id}/files/{small}/text",
        content=b'{"text": "half \\ud800", "base_version_id": "x"}',
        headers=as_user("alice") | JSON,
    )
    await refused(app, response, 422, None, small)


async def test_a_picture_is_not_text(app: FastAPI, client: httpx.AsyncClient) -> None:
    from conftest import png_bytes

    project_id, file_id = await project_with(client, png_bytes(), "a.png")
    await refused(app, await edit(client, project_id, file_id, "x\n"), 422, "not_text", file_id)


async def test_other_files_versions_and_people_are_not_found(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, file_id = await project_with(client, b"one\n")
    other = await uploaded(client, project_id, b"two\n", "two.txt")
    theirs = await latest_id(client, project_id, other)
    await refused(
        app, await edit(client, project_id, file_id, "x\n", base=theirs), 404, None, file_id
    )
    await refused(
        app, await edit(client, project_id, file_id, "x\n", base="nope"), 404, None, file_id
    )
    response = await edit(client, project_id, file_id, "x\n", uid="bob", base=theirs)
    await refused(app, response, 404, None, file_id)


async def test_project_mode_off_refuses(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id, file_id = await project_with(client, b"one\n")
    base = await latest_id(client, project_id, file_id)
    await set_project_mode(app, False)
    response = await edit(client, project_id, file_id, "x\n", base=base)
    await refused(app, response, 403, None, file_id)


async def test_the_quota_the_version_cap_and_the_disk_floor_refuse(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id, file_id = await project_with(client, b"a" * (600 * 1024))
    await put_limits(client, project_quota_mb=1)
    response = await edit(client, project_id, file_id, "b" * (600 * 1024))
    await refused(app, response, 507, "quota_exceeded", file_id)

    await put_limits(client, project_quota_mb=100)
    monkeypatch.setattr(filestore, "VERSIONS_PER_FILE_MAX", 1)
    response = await edit(client, project_id, file_id, "c\n")
    await refused(app, response, 422, "too_many_versions", file_id)
    monkeypatch.undo()

    disk(monkeypatch, 0)
    await refused(app, await edit(client, project_id, file_id, "d\n"), 507, "low_disk", file_id)
    assert part_files(app) == []


async def test_the_body_cap_admits_a_whole_mebibyte_and_stops_past_its_own(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, file_id = await project_with(client, b"seed\n")
    whole = "\x01" * (MIB - 1) + "\n"
    response = await edit(client, project_id, file_id, whole)
    assert response.status_code == 201, response.text
    base = await latest_id(client, project_id, file_id)
    too_big = b'{"text": "' + b"a" * security.TEXT_EDIT_BODY_MAX_BYTES + b'"}'
    response = await client.put(
        f"/api/projects/{project_id}/files/{file_id}/text",
        content=too_big,
        headers=as_user("alice") | JSON,
    )
    assert response.status_code == 413
    assert await latest_id(client, project_id, file_id) == base


async def test_the_log_line_carries_no_text(
    app: FastAPI, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    project_id, file_id = await project_with(client, b"seed\n")
    caplog.set_level(logging.INFO)
    assert (await edit(client, project_id, file_id, "PLANTED-MARKER\n")).status_code == 201
    lines = [r.getMessage() for r in caplog.records if r.name.startswith("bungalow")]
    assert any(line.startswith("project file edited ") for line in lines)
    assert not any("PLANTED-MARKER" in line for line in lines)


# --- the person's own -------------------------------------------------------------------


async def test_history_serves_the_action(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id, file_id = await project_with(client, b"one\n")
    await edit(client, project_id, file_id, "two\n")
    response = await client.get(
        f"/api/projects/{project_id}/files/{file_id}/versions", headers=as_user("alice")
    )
    assert [v["action"] for v in response.json()["versions"]][:1] == ["hand_edited"]
    assert response.json()["versions"][0]["writer"] is None


async def test_undo_keeps_a_hand_edit_made_after_the_reply(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    project_id, conversation_id, _ = await written_turn(app, client, fake_openai)
    plan = await file_of(app, "plan.md")
    assert (await edit(client, project_id, plan, "by hand\n")).status_code == 201
    preview = (await file_changes(client, conversation_id)).json()
    kept = next(item for item in preview["files"] if item["path"] == "notes/plan.md")
    assert (kept["outcome"], kept["why"], kept["by"]) == ("keep", "changed", {"kind": "you"})


async def test_a_models_edit_on_the_old_base_is_refused_as_changed(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, conversation_id = await project_chat(app, client)
    plan = await file_of(app, "plan.md")

    async def by_hand() -> None:
        assert (await edit(client, project_id, plan, PLAN + "by hand\n")).status_code == 201

    after_runner(monkeypatch, by_hand, calls=("edit_file",), at=1)
    edit_call = {"path": "notes/plan.md", "old_text": "plan line 1\n", "new_text": "first\n"}
    step(fake_openai, call("edit_file", edit_call, call_id="e0"))
    answer(fake_openai, "stopped")
    events = sse(await send(client, conversation_id, "edit", stream=True))
    assert events[-1]["type"] == "done", events[-1]
    (result,) = tool_rows(await rows(app, conversation_id))
    assert result["tool_status"] == "error"
    assert "changed while this call ran" in result["content"]
    assert await stored(app, plan) == (PLAN + "by hand\n").encode()


async def test_a_hand_edit_is_never_marked_and_clears_a_models_mark(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, chat_id = await setup(app, client)
    notes = await uploaded(client, project_id, b"v1\n", "notes.md")
    await seen(client, project_id)
    await tool_write(app, project_id, chat_id, "t1", "v2\n", entry_id=notes)
    assert await marks(client, project_id) == {"notes.md": True}
    assert (await edit(client, project_id, notes, "v3\n")).status_code == 201
    assert await marks(client, project_id) == {"notes.md": False}
    await seen(client, project_id)
    assert (await edit(client, project_id, notes, "v4\n")).status_code == 201
    assert await marks(client, project_id) == {"notes.md": False}
