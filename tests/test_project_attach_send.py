"""Project-file attachments on the send path: what goes upstream (text
decoded to UTF-8 and labelled with the path, images and PDF pages as their
copies), the same bytes turn after turn, versions a chat keeps after the
file changes or goes, copies made again before admission (at the row's
size, weighed as they came out, with a notice when one can't be), the
claim's project rule on both of its checks, the wire's ``project`` and when
a newer version exists, Undo, compaction, the title, and a project delete
that reaches only its own rows."""

import base64
import json
import shutil
from typing import Any

import httpx
import pytest
from conftest import as_user, png_bytes, upload_attachment
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from pdf_fixtures import simple_pdf
from test_attachment_send import detail, last_messages, send
from test_attachments import wait_until
from test_files_upload import execute, new_project, query
from test_project_attach import JSON, VISION, attach, blob_of, chat, folder, seed, upload

from bungalow import attachments, copies, filestore, sendgate, turnrun
from bungalow.db import connect, db_path
from bungalow.routes import conversations as conversation_routes
from bungalow.streamhub import hub

TEXT = "naïve café — 日本語\nline two\n"


def text_blocks(message: dict[str, Any]) -> str:
    content = message["content"]
    if isinstance(content, str):
        return content
    return "".join(part["text"] for part in content if part["type"] == "text")


def image_urls(message: dict[str, Any]) -> list[str]:
    content = message["content"]
    if isinstance(content, str):
        return []
    return [part["image_url"]["url"] for part in content if part["type"] == "image_url"]


def data_url(path: Any) -> str:
    return f"data:{copies.mime_of(path)};base64," + base64.b64encode(path.read_bytes()).decode()


async def attached(
    client: httpx.AsyncClient, project_id: str, entry: dict[str, Any], conversation_id: str
) -> dict[str, Any]:
    response = await attach(client, project_id, entry, {"conversation_id": conversation_id})
    assert response.status_code == 201, response.text
    return response.json()


async def sent_ok(
    client: httpx.AsyncClient, conversation_id: str, content: str, ids: list[str]
) -> dict[str, Any]:
    response = await send(client, conversation_id, content, ids)
    assert response.status_code == 201, response.text
    return response.json()


# --- what goes upstream ------------------------------------------------------------


async def test_text_goes_as_a_fenced_utf8_block_labelled_with_its_path(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    project_id = await new_project(client)
    docs = await folder(client, project_id, "docs")
    entry = await upload(client, project_id, TEXT.encode(), "decisions.md", folder_id=docs)
    conversation_id = await chat(client, project_id)
    row = await attached(client, project_id, entry, conversation_id)
    result = await sent_ok(client, conversation_id, "Read this", [row["id"]])
    expected = "Read this" + attachments.inline_text_block("docs/decisions.md", TEXT)
    assert last_messages(fake_openai)[-1] == {"role": "user", "content": expected}
    assert 'text name="docs/decisions.md"' in expected
    assert result["user_message"]["attachments"] == [
        {
            "id": row["id"],
            "kind": "text",
            "filename": "docs/decisions.md",
            "mime": "text/plain",
            "size": len(TEXT.encode()),
            "source_id": None,
            "page": None,
            "project": {
                "project_id": project_id,
                "file_id": entry["id"],
                "number": 1,
                "latest": 1,
                "newer": False,
            },
        }
    ]
    # The next turn sends the same bytes.
    first = json.dumps(last_messages(fake_openai)[0])
    await sent_ok(client, conversation_id, "And again", [])
    assert json.dumps(last_messages(fake_openai)[0]) == first


@pytest.mark.parametrize(
    "data",
    [
        b"\xef\xbb\xbf" + TEXT.encode(),
        TEXT.encode("utf-16"),
        b"\xfe\xff" + TEXT.encode("utf-16-be"),
        b"\xff\xfe" + TEXT.encode("utf-16-le"),
        TEXT.encode("utf-32"),
    ],
)
async def test_every_text_encoding_arrives_as_utf8_without_the_bom(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, data: bytes
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, data, "n.txt")
    assert entry["latest"]["reader"] == "text"
    conversation_id = await chat(client, project_id)
    row = await attached(client, project_id, entry, conversation_id)
    await sent_ok(client, conversation_id, "", [row["id"]])
    content = last_messages(fake_openai)[-1]["content"]
    assert content == attachments.inline_text_block("n.txt", TEXT)
    assert "\ufeff" not in content


async def test_images_and_pdf_pages_go_as_their_copies(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    picture = await upload(client, project_id, png_bytes((50, 30)), "p.png")
    document = await upload(client, project_id, simple_pdf(2), "d.pdf")
    conversation_id = await chat(client, project_id)
    image_row = await attached(client, project_id, picture, conversation_id)
    doc_row = await attached(client, project_id, document, conversation_id)
    await sent_ok(client, conversation_id, "look", [image_row["id"], doc_row["id"]])
    message = last_messages(fake_openai)[-1]
    picture_blob = await blob_of(app, picture["latest"]["id"])
    document_blob = await blob_of(app, document["latest"]["id"])
    expected = [data_url(copies.image_file(data_dir, picture_blob, 2048))] + [
        data_url(copies.page_file(data_dir, document_blob, 2048, n)) for n in (1, 2)
    ]
    assert image_urls(message) == expected
    assert text_blocks(message) == "look"  # the document itself is never sent
    view = await detail(client, conversation_id)
    image_bytes = image_row["size"] + sum(
        copies.page_file(data_dir, document_blob, 2048, n).stat().st_size for n in (1, 2)
    )
    assert view["context"]["image_bytes"] == image_bytes
    sent = view["messages"][0]["attachments"]
    assert [a["kind"] for a in sent] == ["image", "document", "image", "image"]
    assert sent[1]["project"]["file_id"] == document["id"]
    assert sent[0]["project"]["file_id"] == picture["id"]
    assert sent[2]["project"] is None and sent[3]["project"] is None


async def test_a_long_path_label_still_names_the_file_upstream(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    project_id = await new_project(client)
    parent = None
    for n in range(16):
        parent = await folder(client, project_id, f"{n:02d}" + "f" * 40, parent)
    entry = await upload(client, project_id, b"deep text", "the-file.md", folder_id=parent)
    conversation_id = await chat(client, project_id)
    row = await attached(client, project_id, entry, conversation_id)
    await sent_ok(client, conversation_id, "", [row["id"]])
    content = last_messages(fake_openai)[-1]["content"]
    info = content.lstrip("\n").splitlines()[0]
    assert info.startswith('```text name="…/') and info.endswith('/the-file.md"')


async def test_versions_a_chat_keeps_are_still_sent(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    project_id = await new_project(client)
    kept = await upload(client, project_id, b"the old words", "a.txt")
    gone = await upload(client, project_id, b"a file deleted later", "b.txt")
    conversation_id = await chat(client, project_id)
    ids = [
        (await attached(client, project_id, kept, conversation_id))["id"],
        (await attached(client, project_id, gone, conversation_id))["id"],
    ]
    await sent_ok(client, conversation_id, "keep these", ids)
    await upload(client, project_id, b"the new words", "a.txt", on_conflict="replace")
    alice = as_user("alice") | JSON
    deleted = await client.delete(
        f"/api/projects/{project_id}/files/{kept['id']}/versions/{kept['latest']['id']}",
        headers=alice,
    )
    assert deleted.status_code == 204
    await client.delete(f"/api/projects/{project_id}/entries/{gone['id']}", headers=alice)
    states = await query(
        app,
        "SELECT hidden_at IS NOT NULL, entry_id IS NULL FROM project_file_versions"
        " WHERE id IN (?, ?) ORDER BY entry_id IS NULL",
        kept["latest"]["id"],
        gone["latest"]["id"],
    )
    assert states == [(1, 0), (0, 1)]  # one hidden, one detached
    await sent_ok(client, conversation_id, "still there?", [])
    first = last_messages(fake_openai)[0]["content"]
    assert "the old words" in first and "a file deleted later" in first
    assert "no longer available" not in first
    project = (await detail(client, conversation_id))["messages"][0]["attachments"]
    assert project[0]["project"] == {
        "project_id": project_id,
        "file_id": kept["id"],
        "number": 1,
        "latest": 2,
        "newer": True,
    }
    assert project[1]["project"] == {
        "project_id": project_id,
        "file_id": None,
        "number": 1,
        "latest": None,
        "newer": False,
    }


async def test_a_newer_version_is_reported_by_content_not_by_number(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"version one", "n.md")
    first_version = entry["latest"]["id"]
    conversation_id = await chat(client, project_id)
    row = await attached(client, project_id, entry, conversation_id)
    await sent_ok(client, conversation_id, "one", [row["id"]])

    async def project_of() -> dict[str, Any]:
        view = await detail(client, conversation_id)
        return view["messages"][0]["attachments"][0]

    shown = await project_of()
    assert shown["project"] == {
        "project_id": project_id,
        "file_id": entry["id"],
        "number": 1,
        "latest": 1,
        "newer": False,
    }
    await upload(client, project_id, b"version two", "n.md", on_conflict="replace")
    assert (await project_of())["project"]["newer"] is True
    alice = as_user("alice") | JSON
    restored = await client.post(
        f"/api/projects/{project_id}/files/{entry['id']}/versions/{first_version}/restore",
        json={},
        headers=alice,
    )
    assert restored.status_code == 201, restored.text
    shown = await project_of()
    assert (shown["project"]["latest"], shown["project"]["newer"]) == (3, False)
    renamed = await client.put(
        f"/api/projects/{project_id}/entries/{entry['id']}", json={"name": "r.md"}, headers=alice
    )
    assert renamed.status_code == 200
    box = await folder(client, project_id, "box")
    moved = await client.post(
        f"/api/projects/{project_id}/entries/move",
        json={"ids": [entry["id"]], "to": box},
        headers=alice,
    )
    assert moved.status_code == 200, moved.text
    after = await project_of()
    assert after["filename"] == "n.md"
    assert after["project"] == shown["project"]


# --- remakes before admission -----------------------------------------------------------


async def test_a_missing_copy_is_made_again_at_the_rows_size_and_sent(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    picture = await upload(client, project_id, png_bytes((900, 600)), "p.png")
    conversation_id = await chat(client, project_id)
    row = await attached(client, project_id, picture, conversation_id)
    await execute(app, "UPDATE attachments SET copy_dim = 300 WHERE id = ?", row["id"])
    blob_id = await blob_of(app, picture["latest"]["id"])
    shutil.rmtree(copies.copies_root(data_dir))
    result = await sent_ok(client, conversation_id, "see", [row["id"]])
    copy = copies.image_file(data_dir, blob_id, 300)
    assert copy is not None and copies.image_file(data_dir, blob_id, 2048) is None
    assert image_urls(last_messages(fake_openai)[-1]) == [data_url(copy)]
    assert result["notices"] == []


async def test_a_page_named_through_its_document_is_repaired(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """The claim's second SELECT brings the pages; they carry what a remake
    needs, so one page gone is rendered again, not sent as a note."""
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    document = await upload(client, project_id, simple_pdf(3), "d.pdf")
    conversation_id = await chat(client, project_id)
    row = await attached(client, project_id, document, conversation_id)
    blob_id = await blob_of(app, document["latest"]["id"])
    copies.page_file(data_dir, blob_id, 2048, 2).unlink()
    result = await sent_ok(client, conversation_id, "", [row["id"]])
    assert len(image_urls(last_messages(fake_openai)[-1])) == 3
    assert result["notices"] == []
    assert copies.complete_set(data_dir, blob_id, 2048, 3)


async def test_an_empty_copy_is_made_again_and_sent_with_its_bytes(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """An empty image copy or page (a crash before its data reached the
    disk) is made again before the send, never sent as an empty picture."""
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    picture = await upload(client, project_id, png_bytes((50, 30)), "p.png")
    document = await upload(client, project_id, simple_pdf(3), "d.pdf")
    conversation_id = await chat(client, project_id)
    ids = [
        (await attached(client, project_id, entry, conversation_id))["id"]
        for entry in (picture, document)
    ]
    picture_blob = await blob_of(app, picture["latest"]["id"])
    document_blob = await blob_of(app, document["latest"]["id"])
    copies.image_file(data_dir, picture_blob, 2048).write_bytes(b"")
    copies.page_file(data_dir, document_blob, 2048, 2).write_bytes(b"")
    result = await sent_ok(client, conversation_id, "look", ids)
    assert result["notices"] == []
    copy = copies.image_file(data_dir, picture_blob, 2048)
    pages = [copies.page_file(data_dir, document_blob, 2048, n) for n in (1, 2, 3)]
    assert copy is not None and all(page is not None for page in pages)
    urls = image_urls(last_messages(fake_openai)[-1])
    assert urls == [data_url(copy), *(data_url(page) for page in pages)]
    assert all(len(url) > len("data:image/png;base64,") for url in urls)


async def test_a_picture_that_cannot_be_made_again_is_a_note_and_a_notice(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    first = await upload(client, project_id, png_bytes((20, 20)), "one.png")
    second = await upload(client, project_id, png_bytes((21, 21)), "two.png")
    conversation_id = await chat(client, project_id)
    ids = [
        (await attached(client, project_id, entry, conversation_id))["id"]
        for entry in (first, second)
    ]
    for entry in (first, second):
        blob_id = await blob_of(app, entry["latest"]["id"])
        copies.image_file(data_dir, blob_id, 2048).unlink()
        filestore.blob_path(data_dir, blob_id).unlink()
    result = await sent_ok(client, conversation_id, "hi", ids)
    assert result["notices"] == [
        {
            "code": "attachments_missing",
            "detail": "2 attachments couldn't be sent this time: their pictures couldn't be"
            " made again.",
        }
    ]
    content = last_messages(fake_openai)[-1]["content"]
    assert content == (
        "hi\n\n[Attached file: one.png — no longer available]"
        "\n\n[Attached file: two.png — no longer available]"
    )
    assert conversation_routes.attachments_missing_notice(1)["detail"] == (
        "1 attachment couldn't be sent this time: its picture couldn't be made again."
    )


async def test_a_larger_remake_is_weighed_as_it_came_out(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    picture = await upload(client, project_id, png_bytes((40, 40)), "p.png")
    conversation_id = await chat(client, project_id)
    row = await attached(client, project_id, picture, conversation_id)
    blob_id = await blob_of(app, picture["latest"]["id"])
    real_write = copies.write_image
    grown = 5000

    def larger(data_dir: Any, blob: str, dim: int, project_id: Any = None) -> Any:
        path = real_write(data_dir, blob, dim, project_id)
        with path.open("ab") as handle:
            handle.write(b"\x00" * grown)
        return path

    monkeypatch.setattr(copies, "write_image", larger)
    weights: list[int] = []
    real_acquire = sendgate.gate.acquire

    async def spy(weight: int) -> float:
        weights.append(weight)
        return await real_acquire(weight)

    monkeypatch.setattr(sendgate.gate, "acquire", spy)
    copies.image_file(data_dir, blob_id, 2048).unlink()
    monkeypatch.setattr(sendgate.gate, "max_image_bytes", lambda: row["size"] + grown - 1)
    refused = await send(client, conversation_id, "see", [row["id"]])
    assert refused.status_code == 422
    assert refused.json()["detail"] == {
        "error": "images_over_budget",
        "image_bytes": row["size"] + grown,
        "max_image_bytes": row["size"] + grown - 1,
    }
    monkeypatch.setattr(sendgate.gate, "max_image_bytes", lambda: 10**9)
    await sent_ok(client, conversation_id, "see", [row["id"]])
    assert weights == [sendgate.weight_of(row["size"] + grown)]


async def test_the_meter_reads_no_attachment_file(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    project_id = await new_project(client)
    text = await upload(client, project_id, b"x" * 4000, "t.txt")
    picture = await upload(client, project_id, png_bytes(), "p.png")
    conversation_id = await chat(client, project_id)
    ids = [
        (await attached(client, project_id, entry, conversation_id))["id"]
        for entry in (text, picture)
    ]
    await sent_ok(client, conversation_id, "", ids)
    await execute(app, "UPDATE messages SET prompt_tokens = NULL")

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the estimate read an attachment")

    for module, name in (
        (filestore, "read_text"),
        (attachments, "read_data_url"),
        (attachments, "read_text"),
        (copies, "row_copy"),
    ):
        monkeypatch.setattr(module, name, forbidden)
    context = (await detail(client, conversation_id))["context"]
    assert context["source"] == "estimate"
    assert context["added_estimate"] >= 1000 + 1024


async def test_an_unknown_encoding_is_a_note_not_a_failure(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"words", "w.txt")
    conversation_id = await chat(client, project_id)
    row = await attached(client, project_id, entry, conversation_id)
    await execute(app, "UPDATE project_file_versions SET text_encoding = 'utf-7'")
    await sent_ok(client, conversation_id, "read", [row["id"]])
    assert last_messages(fake_openai)[-1]["content"] == (
        "read\n\n[Attached file: w.txt — no longer available]"
    )


async def test_an_attachment_only_message_is_titled_by_the_file_name(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    docs = await folder(client, project_id, "docs")
    entry = await upload(client, project_id, b"d", "decisions.md", folder_id=docs)
    conversation_id = await chat(client, project_id)
    row = await attached(client, project_id, entry, conversation_id)
    await sent_ok(client, conversation_id, "", [row["id"]])
    assert (await detail(client, conversation_id))["title"] == "decisions.md"


# --- the claim's project rule ---------------------------------------------------------------


async def test_only_a_chat_of_the_same_project_can_send_a_version_row(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"project words", "w.txt")
    staged = await attach(client, project_id, entry, VISION)
    row_id = staged.json()["id"]
    simple = await chat(client, None)
    elsewhere = await chat(client, await new_project(client, name="Other"))
    for conversation_id in (simple, elsewhere):
        # Refused by the claim, before anything streams.
        response = await send(client, conversation_id, "steal", [row_id], stream=True)
        assert (response.status_code, response.json()) == (
            404,
            {"detail": "attachment not found"},
        )
    # Staged on the new-chat page: the project's first chat claims it.
    new = await chat(client, project_id)
    await sent_ok(client, new, "mine", [row_id])
    assert "project words" in last_messages(fake_openai)[-1]["content"]
    # A Simple upload still goes into a project chat.
    simple_upload = await upload_attachment(client, b"simple bytes", filename="s.txt")
    await sent_ok(client, new, "and this", [simple_upload["id"]])


async def test_the_link_rechecks_the_project(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed(app)
    project_id = await new_project(client)
    other_project = await new_project(client, name="Other")
    entry = await upload(client, project_id, b"w", "w.txt")
    row_id = (await attach(client, project_id, entry, VISION)).json()["id"]
    other_chat = await chat(client, other_project)
    await execute(
        app,
        "INSERT INTO messages (id, conversation_id, role, content, created_at)"
        " VALUES ('m-other', ?, 'user', '', 't')",
        other_chat,
    )
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        for project in (other_project, None):
            with pytest.raises(turnrun.AttachmentUnavailable):
                await turnrun._link_attachments(
                    conn, "alice", [row_id], "m-other", project
                )
            await conn.rollback()
        await turnrun._link_attachments(conn, "alice", [row_id], "m-other", project_id)
        await conn.commit()
    finally:
        await conn.close()
    assert await query(app, "SELECT message_id FROM attachments WHERE id = ?", row_id) == [
        ("m-other",)
    ]


async def test_a_project_delete_reaches_only_its_own_rows(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    doomed, kept = await new_project(client), await new_project(client, name="Kept")
    doomed_entry = await upload(client, doomed, b"doomed", "d.txt")
    kept_entry = await upload(client, kept, b"kept", "k.txt")
    doomed_chat, kept_chat = await chat(client, doomed), await chat(client, kept)
    for project_id, entry, conversation_id in (
        (doomed, doomed_entry, doomed_chat),
        (kept, kept_entry, kept_chat),
    ):
        row = await attached(client, project_id, entry, conversation_id)
        await sent_ok(client, conversation_id, "x", [row["id"]])
        await attach(client, project_id, entry, VISION)
    before = await query(
        app,
        "SELECT id FROM attachments WHERE version_id = ? ORDER BY id",
        kept_entry["latest"]["id"],
    )
    assert len(before) == 2
    response = await client.delete(f"/api/projects/{doomed}", headers=as_user("alice") | JSON)
    assert response.status_code == 204, response.text
    assert await query(app, "SELECT id FROM attachments ORDER BY id") == before
    crossing = await query(
        app,
        "SELECT COUNT(*) FROM attachments a JOIN project_file_versions v"
        " ON v.owner_uid = a.user_uid AND v.id = a.version_id"
        " JOIN messages m ON m.id = a.message_id JOIN conversations c ON c.id = m.conversation_id"
        " WHERE c.project_id IS NOT v.project_id",
    )
    assert crossing == [(0,)]


# --- Undo and compaction --------------------------------------------------------------------


async def test_undo_returns_version_rows_and_a_resend_keeps_the_version(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"pinned words", "p.md")
    conversation_id = await chat(client, project_id)
    row = await attached(client, project_id, entry, conversation_id)
    await sent_ok(client, conversation_id, "read", [row["id"]])
    undone = await client.post(
        f"/api/conversations/{conversation_id}/undo", json={}, headers=as_user("alice") | JSON
    )
    assert undone.status_code == 200, undone.text
    returned = undone.json()["attachments"]
    assert [a["id"] for a in returned] == [row["id"]]
    assert returned[0]["project"] == {
        "project_id": project_id,
        "file_id": entry["id"],
        "number": 1,
        "latest": 1,
        "newer": False,
    }
    await upload(client, project_id, b"replaced words", "p.md", on_conflict="replace")
    await sent_ok(client, conversation_id, "read", [row["id"]])
    content = last_messages(fake_openai)[-1]["content"]
    assert "pinned words" in content and "replaced words" not in content


async def test_compaction_reads_version_rows_and_remakes_their_pictures(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    text = await upload(client, project_id, b"the summarised file", "s.md")
    picture = await upload(client, project_id, png_bytes((30, 30)), "p.png")
    conversation_id = await chat(client, project_id)
    ids = [
        (await attached(client, project_id, entry, conversation_id))["id"]
        for entry in (text, picture)
    ]
    await sent_ok(client, conversation_id, "q1", ids)
    for n in (2, 3):
        await sent_ok(client, conversation_id, f"q{n}", [])
    blob_id = await blob_of(app, picture["latest"]["id"])
    copies.image_file(data_dir, blob_id, 2048).unlink()
    fake_openai.script("A summary.")
    response = await client.post(
        f"/api/conversations/{conversation_id}/compact", json={}, headers=as_user("alice") | JSON
    )
    assert response.status_code == 202, response.text

    def finished() -> bool:
        generation = hub.get(conversation_id)
        return generation is None or generation.done

    await wait_until(finished)
    request = fake_openai.completion_bodies()[-1]
    first = request["messages"][0]
    assert "the summarised file" in text_blocks(first)
    copy = copies.image_file(data_dir, blob_id, 2048)
    assert copy is not None and image_urls(first) == [data_url(copy)]
