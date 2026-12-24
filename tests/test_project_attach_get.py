"""``GET /api/attachments/{id}`` for rows made from project files: pictures
from their copies (made again when missing, at the row's size, the page
count looked up among the owner's rows only), text as the UTF-8 the model
saw — streamed, never read whole — and a PDF only as an octet-stream
download; versions a chat keeps are served, another user's rows are not
found, and while Project Mode is off nothing is read at all."""

import json
import shutil
from pathlib import Path
from typing import Any, Self

import httpx
import pytest
from conftest import as_user, png_bytes
from fastapi import FastAPI
from pdf_fixtures import simple_pdf
from test_files_upload import DiskUsage, execute, new_project, query
from test_modes import switch
from test_project_attach import JSON, VISION, attach, blob_of, seed, upload

from bungalow import copies, filestore

TEXT = "naïve café — 日本語\n" * 100


class BoundedReads:
    """A file every read of which must be one chunk at most."""

    def __init__(self, handle: Any) -> None:
        self._handle = handle

    def read(self, size: int | None = -1) -> bytes:
        if size is None or size < 0 or size > filestore.TEXT_CHUNK_BYTES:
            raise AssertionError(f"read({size}) of a text blob")
        return self._handle.read(size)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self._handle.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._handle, name)


async def fetch(
    client: httpx.AsyncClient, attachment_id: str, uid: str = "alice"
) -> httpx.Response:
    return await client.get(f"/api/attachments/{attachment_id}", headers=as_user(uid))


async def staged(
    client: httpx.AsyncClient, project_id: str, data: bytes, name: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    entry = await upload(client, project_id, data, name)
    response = await attach(client, project_id, entry, VISION)
    assert response.status_code == 201, response.text
    return entry, response.json()


async def test_pictures_are_served_inline_from_their_copies(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    picture, image_row = await staged(client, project_id, png_bytes((60, 40)), "photo.png")
    document, doc_row = await staged(client, project_id, simple_pdf(2), "d.pdf")
    picture_blob = await blob_of(app, picture["latest"]["id"])
    document_blob = await blob_of(app, document["latest"]["id"])
    response = await fetch(client, image_row["id"])
    copy = copies.image_file(data_dir, picture_blob, 2048)
    assert (response.status_code, response.content) == (200, copy.read_bytes())
    assert response.headers["content-type"] == "image/png"
    assert response.headers["content-disposition"].startswith("inline;")
    assert response.headers["cache-control"] == "private, no-store"
    for page in doc_row["pages"]:
        response = await fetch(client, page["id"])
        path = copies.page_file(data_dir, document_blob, 2048, page["page"])
        assert (response.status_code, response.content) == (200, path.read_bytes())
        assert response.headers["content-type"] == copies.mime_of(path)
        assert response.headers["content-disposition"].startswith("inline;")


async def test_a_missing_picture_is_made_again(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    picture, image_row = await staged(client, project_id, png_bytes((700, 350)), "p.png")
    document, doc_row = await staged(client, project_id, simple_pdf(3), "d.pdf")
    await execute(app, "UPDATE attachments SET copy_dim = 200 WHERE id = ?", image_row["id"])
    shutil.rmtree(copies.copies_root(data_dir))
    response = await fetch(client, image_row["id"])
    assert response.status_code == 200
    copy = copies.image_file(data_dir, await blob_of(app, picture["latest"]["id"]), 200)
    assert copy is not None and response.content == copy.read_bytes()
    # A page's set comes back whole: every page the document's rows name.
    response = await fetch(client, doc_row["pages"][0]["id"])
    assert response.status_code == 200
    blob_id = await blob_of(app, document["latest"]["id"])
    assert copies.complete_set(data_dir, blob_id, 2048, 3)


async def test_the_page_count_for_a_remake_is_the_owners(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    document, doc_row = await staged(client, project_id, simple_pdf(2), "d.pdf")
    await execute(
        app,
        "INSERT OR IGNORE INTO users (uid, username, is_seen_admin, last_seen)"
        " VALUES ('bob', 'bob', 0, 't')",
    )
    await execute(
        app,
        "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
        " stored_path, token_estimate, created_at, source_id, page)"
        " VALUES (?, NULL, 'bob', 'image', 'x', 'image/png', 1, 'attachments/bob/x.png', 1,"
        " 't', ?, 99)",
        filestore.new_id(),
        doc_row["id"],
    )
    shutil.rmtree(copies.copies_root(data_dir))
    assert (await fetch(client, doc_row["pages"][1]["id"])).status_code == 200
    blob_id = await blob_of(app, document["latest"]["id"])
    meta = json.loads((copies.set_dir(data_dir, blob_id, 2048) / "meta.json").read_text())
    assert meta == {"pages": 2, "dim": 2048}


async def test_a_picture_that_cannot_be_made_is_not_found_or_low_disk(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    picture, image_row = await staged(client, project_id, png_bytes(), "p.png")
    blob_id = await blob_of(app, picture["latest"]["id"])
    copies.image_file(data_dir, blob_id, 2048).unlink()
    free = 4096 * filestore.MIB + copies.COPY_IMAGE_EXTRA - 1
    monkeypatch.setattr(shutil, "disk_usage", lambda path: DiskUsage(0, 0, free))
    response = await fetch(client, image_row["id"])
    assert response.status_code == 507
    assert response.json()["detail"]["error"] == "low_disk"
    monkeypatch.undo()
    filestore.blob_path(data_dir, blob_id).unlink()
    response = await fetch(client, image_row["id"])
    assert (response.status_code, response.json()) == (404, {"detail": "attachment not found"})
    await execute(app, "UPDATE attachments SET copy_dim = NULL WHERE id = ?", image_row["id"])
    assert (await fetch(client, image_row["id"])).status_code == 404


@pytest.mark.parametrize(
    ("data", "encoding"),
    [
        (TEXT.encode(), "utf-8"),
        (b"\xef\xbb\xbf" + TEXT.encode(), "utf-8-bom"),
        (TEXT.encode("utf-16"), "utf-16"),
        (b"\xfe\xff" + TEXT.encode("utf-16-be"), "utf-16"),
        (TEXT.encode("utf-32"), "utf-32"),
    ],
    ids=["utf-8", "utf-8-bom", "utf-16", "utf-16-be", "utf-32"],
)
async def test_text_is_served_as_the_utf8_the_model_saw_and_streamed(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    data: bytes,
    encoding: str,
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry, row = await staged(client, project_id, data, "notes.txt")
    assert entry["latest"]["text_encoding"] == encoding

    def whole(*args: Any) -> Any:
        raise AssertionError("the text was read whole")

    real_open, real_iter = Path.open, filestore.iter_utf8
    yielded: list[int] = []

    def bounded_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real_open(self, mode, *args, **kwargs)
        return BoundedReads(handle) if "b" in mode else handle

    def counted(path: Path, encoding: str, project_id: Any = None) -> Any:
        chunks = real_iter(path, encoding, project_id)
        return (yielded.append(len(chunk)) or chunk for chunk in chunks)

    for name in ("read_text", "read_text_preview"):
        monkeypatch.setattr(filestore, name, whole)
    monkeypatch.setattr(Path, "read_bytes", whole)
    monkeypatch.setattr(Path, "open", bounded_open)
    monkeypatch.setattr(filestore, "iter_utf8", counted)
    monkeypatch.setattr(filestore, "TEXT_CHUNK_BYTES", 101)
    response = await fetch(client, row["id"])
    assert response.status_code == 200
    assert response.content == TEXT.encode()
    if encoding != "utf-8":  # UTF-8 goes out as the stored file itself
        assert len(yielded) > 1
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert 'filename="notes.txt"' in response.headers["content-disposition"]
    assert response.headers["cache-control"] == "private, no-store"


async def test_an_unknown_encoding_or_a_gone_blob_is_not_found(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    entry, row = await staged(client, project_id, "words".encode("utf-16"), "w.txt")
    await execute(app, "UPDATE project_file_versions SET text_encoding = 'utf-7'")
    assert (await fetch(client, row["id"])).status_code == 404
    await execute(app, "UPDATE project_file_versions SET text_encoding = 'utf-16'")
    assert (await fetch(client, row["id"])).status_code == 200
    filestore.blob_path(data_dir, await blob_of(app, entry["latest"]["id"])).unlink()
    assert (await fetch(client, row["id"])).status_code == 404


async def test_a_pdf_is_only_ever_an_octet_stream_download(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    data = simple_pdf(1)
    _, row = await staged(client, project_id, data, "report.pdf")
    response = await fetch(client, row["id"])
    assert (response.status_code, response.content) == (200, data)
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert 'filename="report.pdf"' in response.headers["content-disposition"]


async def test_versions_a_chat_keeps_are_served_and_others_rows_are_not(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    chat = await client.post(
        "/api/conversations", json={**VISION, "project_id": project_id}, headers=as_user("alice")
    )
    chat_id = chat.json()["id"]
    entry = await upload(client, project_id, b"first words", "a.txt")
    row = (await attach(client, project_id, entry, {"conversation_id": chat_id})).json()
    sent = await client.post(
        f"/api/conversations/{chat_id}/messages",
        json={"content": "x", "attachment_ids": [row["id"]]},
        headers=as_user("alice"),
    )
    assert sent.status_code == 201, sent.text
    await upload(client, project_id, b"second words", "a.txt", on_conflict="replace")
    alice = as_user("alice") | JSON
    deleted = await client.delete(
        f"/api/projects/{project_id}/files/{entry['id']}/versions/{entry['latest']['id']}",
        headers=alice,
    )
    assert deleted.status_code == 204
    assert (await fetch(client, row["id"])).content == b"first words"  # hidden
    await client.delete(f"/api/projects/{project_id}/entries/{entry['id']}", headers=alice)
    assert await query(app, "SELECT entry_id FROM project_file_versions") == [(None,)]
    assert (await fetch(client, row["id"])).content == b"first words"  # detached
    foreign = await fetch(client, row["id"], uid="bob")
    assert (foreign.status_code, foreign.json()) == (404, {"detail": "attachment not found"})


async def test_while_off_nothing_is_read(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    picture, row = await staged(client, project_id, png_bytes(), "p.png")
    copies.image_file(data_dir, await blob_of(app, picture["latest"]["id"]), 2048).unlink()

    async def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("read while off")

    monkeypatch.setattr(copies, "remake", forbidden)
    await switch(client, False)
    response = await fetch(client, row["id"])
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "project_mode_off"
