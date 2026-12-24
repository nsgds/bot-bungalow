"""Attaching a project file version to a message not sent yet (``POST
/api/projects/{id}/files/{fid}/versions/{vid}/attach``): the rows it writes
and the upload shape it answers, both targets, every refusal with its
numbers — the reader, vision, the window, the text size, the page cap, the
pictures' size, the staged cap, low disk — the strict PDF render that
settles a page count or a note, copies reused, repaired or made again when
they vanish, one render for concurrent attaches, and the re-checks inside
its transaction."""

import asyncio
import contextlib
import json
import logging
import shutil
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import as_user, png_bytes, seed_model, upload_attachment
from fastapi import FastAPI
from pdf_fixtures import encrypted_pdf, simple_pdf
from test_copies import stage_row, stand_in_worker
from test_files_routes import slow_worker
from test_files_upload import DiskUsage, execute, new_project, put_file, put_limits, query

from bungalow import copies, filestore, pdf, sendgate
from bungalow.routes import files as files_routes

JSON = {"Content-Type": "application/json"}
VISION = {"endpoint_id": "ep-1", "model": "test-model"}
BLIND = {"endpoint_id": "ep-2", "model": "blind-model"}


async def seed(app: FastAPI) -> None:
    await seed_model(app, vision=True, context_length=65536, max_output_tokens=4096)
    await seed_model(app, endpoint_id="ep-2", model="blind-model", vision=False)


async def upload(
    client: httpx.AsyncClient,
    project_id: str,
    data: bytes,
    name: str,
    *,
    folder_id: str | None = None,
    uid: str = "alice",
    on_conflict: str | None = None,
) -> dict[str, Any]:
    response = await put_file(
        client, project_id, data, name, folder_id=folder_id, uid=uid, on_conflict=on_conflict
    )
    assert response.status_code in (200, 201), response.text
    return response.json()["entry"]


async def folder(
    client: httpx.AsyncClient, project_id: str, name: str, parent: str | None = None
) -> str:
    response = await client.post(
        f"/api/projects/{project_id}/folders",
        json={"name": name, "parent_id": parent},
        headers=as_user("alice"),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def chat(client: httpx.AsyncClient, project_id: str | None, uid: str = "alice") -> str:
    body: dict[str, Any] = dict(VISION)
    if project_id is not None:
        body["project_id"] = project_id
    response = await client.post("/api/conversations", json=body, headers=as_user(uid))
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def attach(
    client: httpx.AsyncClient,
    project_id: str,
    entry: dict[str, Any],
    target: dict[str, str] | None = None,
    *,
    version_id: str | None = None,
    uid: str = "alice",
) -> httpx.Response:
    return await client.post(
        f"/api/projects/{project_id}/files/{entry['id']}/versions/"
        f"{version_id or entry['latest']['id']}/attach",
        json=VISION if target is None else target,
        headers=as_user(uid) | JSON,
    )


async def rows_of(app: FastAPI, version_id: str) -> list[dict[str, Any]]:
    names = (
        "id, message_id, user_uid, kind, filename, mime, size, stored_path, token_estimate,"
        " source_id, page, version_id, copy_dim"
    )
    rows = await query(
        app,
        f"SELECT {names} FROM attachments WHERE version_id = ? ORDER BY source_id IS NOT NULL,"
        " page",
        version_id,
    )
    keys = [name.strip() for name in names.split(",")]
    return [dict(zip(keys, row, strict=True)) for row in rows]


async def blob_of(app: FastAPI, version_id: str) -> str:
    ((blob_id,),) = await query(
        app, "SELECT blob_id FROM project_file_versions WHERE id = ?", version_id
    )
    return blob_id


def detail_of(response: httpx.Response) -> dict[str, Any]:
    return response.json()["detail"]


def spying_worker(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    spawns: list[str] = []
    real = pdf.worker_argv

    def spy(source: Path, out_dir: Path, max_dim: int, max_pages: int, *rest: Any) -> list[str]:
        spawns.append(rest[0] if rest else "strict")
        return real(source, out_dir, max_dim, max_pages, *rest)

    monkeypatch.setattr(pdf, "worker_argv", spy)
    return spawns


# --- what an attach writes -------------------------------------------------------


async def test_a_text_file_attaches_as_one_row_named_by_its_path(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    docs = await folder(client, project_id, "docs")
    notes = await folder(client, project_id, "notes", docs)
    text = "hello, world — ünïcode\n" * 10
    entry = await upload(client, project_id, text.encode(), "decisions.md", folder_id=notes)
    response = await attach(client, project_id, entry)
    assert response.status_code == 201, response.text
    body = response.json()
    tokens = -(-len(text) // 4)
    assert body == {
        "id": body["id"],
        "kind": "text",
        "filename": "docs/notes/decisions.md",
        "mime": "text/plain",
        "size": len(text.encode()),
        "source_id": None,
        "page": None,
        "project": {
            "project_id": project_id,
            "file_id": entry["id"],
            "number": 1,
            "latest": 1,
            "newer": False,
        },
        "token_estimate": tokens,
        "context_length": 65536,
    }
    assert await rows_of(app, entry["latest"]["id"]) == [
        {
            "id": body["id"],
            "message_id": None,
            "user_uid": "alice",
            "kind": "text",
            "filename": "docs/notes/decisions.md",
            "mime": "text/plain",
            "size": len(text.encode()),
            "stored_path": None,
            "token_estimate": tokens,
            "source_id": None,
            "page": None,
            "version_id": entry["latest"]["id"],
            "copy_dim": None,
        }
    ]
    assert not copies.copies_root(app.state.settings.data_dir).exists()


async def test_an_image_attaches_as_its_copy(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    entry = await upload(client, project_id, png_bytes((3000, 1500)), "wide.png")
    response = await attach(client, project_id, entry)
    assert response.status_code == 201, response.text
    body = response.json()
    blob_id = await blob_of(app, entry["latest"]["id"])
    copy = copies.image_file(data_dir, blob_id, 2048)
    assert copy is not None and copy.name == "image-2048.png"
    assert body["size"] == copy.stat().st_size != entry["size"]
    assert (body["kind"], body["mime"], body["token_estimate"]) == ("image", "image/png", 1024)
    (row,) = await rows_of(app, entry["latest"]["id"])
    assert (row["copy_dim"], row["size"], row["stored_path"]) == (2048, copy.stat().st_size, None)
    # A second attach reuses the copy.
    before = copy.stat().st_mtime_ns
    again = await attach(client, project_id, entry)
    assert again.status_code == 201 and again.json()["size"] == body["size"]
    assert copy.stat().st_ino == copies.image_file(data_dir, blob_id, 2048).stat().st_ino
    assert copy.stat().st_mtime_ns >= before


async def test_a_pdf_attaches_as_a_document_and_its_pages(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    reports = await folder(client, project_id, "reports")
    entry = await upload(client, project_id, simple_pdf(3), "Q3.pdf", folder_id=reports)
    again = await upload(client, project_id, simple_pdf(3), "copy.pdf")
    assert entry["latest"]["pdf_pages"] is None
    spawns = spying_worker(monkeypatch)
    response = await attach(client, project_id, entry)
    assert response.status_code == 201, response.text
    assert spawns == ["strict"]
    body = response.json()
    rows = await rows_of(app, entry["latest"]["id"])
    document, *pages = rows
    assert body["id"] == document["id"] and body["kind"] == "document"
    assert body["pages"] == [{"id": row["id"], "page": row["page"]} for row in pages]
    assert body["project"]["file_id"] == entry["id"] and body["token_estimate"] == 3 * 1024
    assert (document["filename"], document["mime"], document["size"]) == (
        "reports/Q3.pdf",
        "application/pdf",
        entry["size"],
    )
    assert document["copy_dim"] == 2048 and document["token_estimate"] == 3 * 1024
    blob_id = await blob_of(app, entry["latest"]["id"])
    for number, row in enumerate(pages, start=1):
        path = copies.page_file(data_dir, blob_id, 2048, number)
        assert path is not None
        assert row["filename"] == f"Q3 p{number}{path.suffix}"
        assert (row["kind"], row["source_id"], row["page"]) == ("image", document["id"], number)
        assert (row["size"], row["copy_dim"], row["mime"]) == (
            path.stat().st_size,
            2048,
            copies.mime_of(path),
        )
    meta = json.loads((copies.set_dir(data_dir, blob_id, 2048) / "meta.json").read_text())
    assert meta == {"pages": 3, "dim": 2048}
    # The count is settled on every version of the person's with these bytes.
    assert await query(app, "SELECT pdf_pages FROM project_file_versions ORDER BY rowid") == [
        (3,),
        (3,),
    ]
    assert not [p for p in copies.copy_dir(data_dir, blob_id).iterdir() if p.name[0] == "."]
    # The wire's project rides on the document only.
    listed = await query(app, "SELECT COUNT(*) FROM attachments WHERE source_id IS NOT NULL")
    assert listed == [(3,)]
    # The same bytes under another name reuse the set: no second render.
    assert (await attach(client, project_id, again)).status_code == 201
    assert spawns == ["strict"]


async def test_a_long_path_keeps_its_file_name(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed(app)
    project_id = await new_project(client)
    parent = None
    names = [f"{n:02d}" + "d" * 30 for n in range(15)]
    for name in names:
        parent = await folder(client, project_id, name, parent)
    entry = await upload(client, project_id, b"deep", "the-file.md", folder_id=parent)
    body = (await attach(client, project_id, entry)).json()
    label = body["filename"]
    assert len("/".join([*names, "the-file.md"])) > 255
    assert len(label) <= 255 and label.startswith("…/") and label.endswith("/the-file.md")
    assert label == "…/" + "/".join([*names[-7:], "the-file.md"])
    assert files_routes._attach_label(["x" * 200, "y" * 255]) == "y" * 255
    assert files_routes._attach_label(["a", "b.md"]) == "a/b.md"


async def test_both_targets_and_the_bad_ones(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed(app)
    project_id = await new_project(client)
    other_project = await new_project(client, name="Other")
    entry = await upload(client, project_id, b"text", "t.txt")
    mine = await chat(client, project_id)
    assert (await attach(client, project_id, entry, {"conversation_id": mine})).status_code == 201
    assert (await attach(client, project_id, entry, VISION)).status_code == 201
    for bad in (
        {},
        {"conversation_id": mine, **VISION},
        {"conversation_id": mine, "model": "test-model"},
        {"endpoint_id": "ep-1"},
        {"conversation_id": "", "endpoint_id": "", "model": ""},
    ):
        response = await attach(client, project_id, entry, bad)
        assert response.status_code == 422, (bad, response.text)
        assert detail_of(response) == {
            "error": "bad_target",
            "message": "Name a chat, or a model for a new chat.",
        }
    simple = await chat(client, None)
    elsewhere = await chat(client, other_project)
    bobs = await chat(client, await new_project(client, uid="bob"), uid="bob")
    picture = await upload(client, project_id, png_bytes(), "p.png")
    for conversation_id in (simple, elsewhere, bobs, "0" * 32):
        response = await attach(client, project_id, picture, {"conversation_id": conversation_id})
        assert (response.status_code, response.json()) == (
            404,
            {"detail": "conversation not found"},
        )
    # Refused before anything was made.
    assert not copies.copies_root(app.state.settings.data_dir).exists()
    for target in (
        {"endpoint_id": "ep-1", "model": "nope"},
        {"endpoint_id": "ep-9", "model": "test-model"},
    ):
        response = await attach(client, project_id, entry, target)
        assert (response.status_code, response.json()) == (404, {"detail": "model not found"})
    await execute(app, "UPDATE model_settings SET enabled = 0 WHERE model = 'test-model'")
    response = await attach(client, project_id, entry, {"conversation_id": mine})
    assert (response.status_code, response.json()) == (404, {"detail": "model not found"})


async def test_versions_that_cannot_be_attached_are_not_found(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    first = await upload(client, project_id, b"one", "t.txt")
    latest = await upload(client, project_id, b"two", "t.txt", on_conflict="replace")
    older = first["latest"]["id"]
    ok = await attach(client, project_id, latest, version_id=older)
    assert ok.status_code == 201  # an older visible version attaches
    assert ok.json()["project"] == {
        "project_id": project_id,
        "file_id": latest["id"],
        "number": 1,
        "latest": 2,
        "newer": True,
    }
    await execute(app, "UPDATE project_file_versions SET hidden_at = 't' WHERE id = ?", older)
    response = await attach(client, project_id, latest, version_id=older)
    assert (response.status_code, response.json()) == (404, {"detail": "version not found"})
    gone = await upload(client, project_id, b"gone", "g.txt")
    await client.delete(
        f"/api/projects/{project_id}/entries/{gone['id']}", headers=as_user("alice") | JSON
    )
    response = await attach(client, project_id, gone)
    assert response.status_code == 404
    bobs_project = await new_project(client, uid="bob")
    bobs = await upload(client, bobs_project, b"bob's", "b.txt", uid="bob")
    for response in (
        await attach(client, bobs_project, bobs),
        await attach(client, project_id, bobs),
        await attach(client, project_id, latest, version_id=bobs["latest"]["id"]),
    ):
        assert response.status_code == 404, response.text


async def test_what_no_model_or_this_model_cannot_read_is_refused(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    stored = await upload(client, project_id, b"\x00\x01binary\xff", "blob.bin")
    utf16 = await upload(client, project_id, "plain".encode("utf-16-le"), "u.txt")
    for entry, note in ((stored, "binary"), (utf16, "utf16_no_bom")):
        response = await attach(client, project_id, entry)
        assert response.status_code == 422
        assert detail_of(response) == {
            "error": "not_readable",
            "message": "No model can read this file: it is stored only.",
            "reader_note": note,
        }
    image = await upload(client, project_id, png_bytes(), "p.png")
    document = await upload(client, project_id, simple_pdf(1), "d.pdf")
    for entry, message in (
        (image, "This model can't see images."),
        (document, "This model can't see images, so it can't read PDF pages."),
    ):
        response = await attach(client, project_id, entry, BLIND)
        assert response.status_code == 422
        assert detail_of(response) == {"error": "no_vision", "message": message}
    assert await query(app, "SELECT COUNT(*) FROM attachments") == [(0,)]
    assert not copies.copies_root(app.state.settings.data_dir).exists()


async def test_the_window_edge_names_the_numbers(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(
        app, endpoint_id="ep-3", model="small", context_length=1000, max_output_tokens=400
    )
    small = {"endpoint_id": "ep-3", "model": "small"}
    project_id = await new_project(client)
    fits = await upload(client, project_id, b"x" * 1376, "fits.md")
    over = await upload(client, project_id, b"x" * 1377, "notes.md")
    assert (await attach(client, project_id, fits, small)).status_code == 201
    response = await attach(client, project_id, over, small)
    assert response.status_code == 422
    assert detail_of(response) == {
        "error": "too_big_for_model",
        "message": "“notes.md” is about 345 tokens, but this model has room for 344: its"
        " 1,000-token context minus the 656 tokens reserved for the reply.",
        "tokens": 345,
        "room": 344,
        "context_length": 1000,
        "reserved": 656,
    }
    await seed_model(
        app,
        endpoint_id="ep-4",
        model="pages",
        context_length=3000,
        max_output_tokens=400,
        vision=True,
    )
    document = await upload(client, project_id, simple_pdf(3), "report.pdf")
    await execute(
        app, "UPDATE project_file_versions SET pdf_pages = 3 WHERE id = ?", document["latest"]["id"]
    )
    response = await attach(client, project_id, document, {"endpoint_id": "ep-4", "model": "pages"})
    assert detail_of(response)["message"] == (
        "“report.pdf”'s 3 pages are about 3,072 tokens, but this model has room for 2,344:"
        " its 3,000-token context minus the 656 tokens reserved for the reply."
    )


async def test_text_past_the_upload_cap_is_refused(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app, endpoint_id="ep-5", model="huge", context_length=10_000_000)
    huge = {"endpoint_id": "ep-5", "model": "huge"}
    await put_limits(client, max_upload_mb=1)
    project_id = await new_project(client)
    at_cap = await upload(client, project_id, b"a" * filestore.MIB, "cap.txt")
    over = await upload(client, project_id, b"a" * (filestore.MIB + 1), "notes.md")
    assert (await attach(client, project_id, at_cap, huge)).status_code == 201
    response = await attach(client, project_id, over, huge)
    assert response.status_code == 422
    assert detail_of(response) == {
        "error": "too_big_to_attach",
        "message": "“notes.md” is 1 MB; at most 1 MB of text can be attached.",
        "size": filestore.MIB + 1,
        "max_bytes": filestore.MIB,
    }


async def test_a_counted_pdf_past_the_page_cap_is_refused_without_a_render(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    await put_limits(client, pdf_max_pages=4)
    project_id = await new_project(client)
    at_cap = await upload(client, project_id, simple_pdf(4), "four.pdf")
    over = await upload(client, project_id, simple_pdf(5), "report.pdf")
    for entry, pages in ((at_cap, 4), (over, 5)):
        await execute(
            app,
            "UPDATE project_file_versions SET pdf_pages = ? WHERE id = ?",
            pages,
            entry["latest"]["id"],
        )
    spawns = spying_worker(monkeypatch)
    response = await attach(client, project_id, over)
    assert response.status_code == 422
    assert detail_of(response) == {
        "error": "too_many_pages",
        "message": "“report.pdf” has 5 pages; at most 4 can be attached (the page limit).",
        "pages": 5,
        "max_pages": 4,
    }
    assert spawns == []
    assert (await attach(client, project_id, at_cap)).status_code == 201
    assert spawns == ["strict"]


async def test_an_uncounted_pdf_past_the_cap_is_counted_by_the_strict_render(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    await put_limits(client, pdf_max_pages=4)
    project_id = await new_project(client)
    entry = await upload(client, project_id, simple_pdf(6), "long.pdf")
    response = await attach(client, project_id, entry)
    assert response.status_code == 422
    assert detail_of(response)["pages"] == 6 and detail_of(response)["max_pages"] == 4
    assert await query(app, "SELECT pdf_pages FROM project_file_versions") == [(6,)]
    blob_id = await blob_of(app, entry["latest"]["id"])
    assert list(copies.copy_dir(app.state.settings.data_dir, blob_id).iterdir()) == []


async def test_an_encrypted_pdf_becomes_stored_when_attached(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, encrypted_pdf(), "locked.pdf")
    await upload(client, project_id, encrypted_pdf(), "twin.pdf")
    response = await attach(client, project_id, entry)
    assert response.status_code == 422
    assert detail_of(response) == {
        "error": "not_readable",
        "message": "No model can read this file: it is stored only.",
        "reader_note": "pdf_encrypted",
    }
    assert await query(app, "SELECT reader, reader_note FROM project_file_versions") == [
        ("stored", "pdf_encrypted"),
        ("stored", "pdf_encrypted"),
    ]


async def test_a_worker_failure_is_attach_failed_and_changes_nothing(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, simple_pdf(2), "slow.pdf")
    monkeypatch.setattr(pdf, "worker_argv", lambda *a: ["sleep", "30"])
    monkeypatch.setattr(pdf, "RENDER_TIMEOUT_S", 0.3)
    response = await attach(client, project_id, entry)
    assert response.status_code == 422
    assert detail_of(response) == {
        "error": "attach_failed",
        "message": "This file couldn't be prepared for the model.",
    }
    assert await query(app, "SELECT reader, pdf_pages FROM project_file_versions") == [
        ("pdf", None)
    ]
    assert await query(app, "SELECT COUNT(*) FROM attachments") == [(0,)]
    blob_id = await blob_of(app, entry["latest"]["id"])
    assert list(copies.copy_dir(app.state.settings.data_dir, blob_id).iterdir()) == []
    image = await upload(client, project_id, b"\x89PNG\r\n\x1a\n" + b"\x00" * 64, "broken.png")
    assert image["latest"]["reader"] == "stored"  # never reaches the decoder
    await execute(
        app, "UPDATE project_file_versions SET reader = 'image' WHERE id = ?", image["latest"]["id"]
    )
    response = await attach(client, project_id, image)
    assert detail_of(response)["error"] == "attach_failed"


async def test_pictures_past_the_send_budget_are_refused_and_never_installed(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    document = await upload(client, project_id, simple_pdf(3), "scan.pdf")
    image = await upload(client, project_id, png_bytes((600, 600)), "big.png")
    monkeypatch.setattr(sendgate.gate, "max_image_bytes", lambda: 100)
    response = await attach(client, project_id, document)
    assert response.status_code == 422
    detail = detail_of(response)
    assert detail["error"] == "images_over_budget" and detail["max_image_bytes"] == 100
    assert detail["image_bytes"] > 100
    assert detail["message"] == (
        f"“scan.pdf” comes to {files_routes._size(detail['image_bytes'])} as pictures, more"
        " than this server can send in one message (100 B)."
    )
    blob_id = await blob_of(app, document["latest"]["id"])
    assert list(copies.copy_dir(data_dir, blob_id).iterdir()) == []
    response = await attach(client, project_id, image)
    assert detail_of(response)["error"] == "images_over_budget"
    image_blob = await blob_of(app, image["latest"]["id"])
    assert copies.image_file(data_dir, image_blob, 2048) is None
    assert await query(app, "SELECT COUNT(*) FROM attachments") == [(0,)]


async def test_copies_are_written_only_above_the_disk_floor(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    await put_limits(client, pdf_max_pages=4)
    project_id = await new_project(client)
    image = await upload(client, project_id, png_bytes(), "p.png")
    document = await upload(client, project_id, simple_pdf(2), "d.pdf")
    text = await upload(client, project_id, b"words", "t.txt")
    other = await upload(client, project_id, png_bytes((5, 5)), "q.png")
    asked: list[int] = []
    real = filestore.disk_ok

    def spy(data_dir: Path, uploads: Any, floor: int, extra: int = 0) -> bool:
        asked.append(extra)
        return real(data_dir, uploads, floor, extra)

    monkeypatch.setattr(filestore, "disk_ok", spy)
    assert (await attach(client, project_id, image)).status_code == 201
    assert (await attach(client, project_id, document)).status_code == 201
    assert asked == [copies.COPY_IMAGE_EXTRA, 4 * copies.PAGE_EXTRA]
    free = 4096 * filestore.MIB + copies.COPY_IMAGE_EXTRA - 1
    monkeypatch.setattr(shutil, "disk_usage", lambda path: DiskUsage(0, 0, free))
    response = await attach(client, project_id, other)
    assert response.status_code == 507
    assert detail_of(response) == {
        "error": "low_disk",
        "message": "The server is low on disk space, so files can't be attached. Tell the admin.",
    }
    # Text writes no copy; a copy already there needs no room.
    assert (await attach(client, project_id, text)).status_code == 201
    assert (await attach(client, project_id, image)).status_code == 201


async def test_the_staged_cap_counts_top_level_rows_only(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"words", "t.txt")
    version_id = entry["latest"]["id"]
    for _ in range(files_routes.STAGED_VERSION_ROWS_MAX - 2):
        await stage_row(app, version_id, "text", None)
    document = await stage_row(app, version_id, "document", 2048)
    for page in range(1, 4):
        await stage_row(app, version_id, "image", 2048, source_id=document, page=page)
    await upload_attachment(client, b"simple", filename="s.txt")  # owns bytes: not counted
    assert (await attach(client, project_id, entry)).status_code == 201
    response = await attach(client, project_id, entry)
    assert response.status_code == 422
    assert detail_of(response) == {
        "error": "too_many_staged",
        "message": "You have 256 attachments waiting in messages not sent yet. Send some, or"
        " wait a day for unsent ones to clear.",
        "max": 256,
    }
    bobs_project = await new_project(client, uid="bob")
    bobs = await upload(client, bobs_project, b"b", "b.txt", uid="bob")
    assert (await attach(client, bobs_project, bobs, uid="bob")).status_code == 201


async def test_at_the_staged_cap_nothing_is_rendered_or_copied(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    text = await upload(client, project_id, b"words", "t.txt")
    document = await upload(client, project_id, simple_pdf(2), "d.pdf")
    picture = await upload(client, project_id, png_bytes((30, 20)), "p.png")
    for _ in range(files_routes.STAGED_VERSION_ROWS_MAX):
        await stage_row(app, text["latest"]["id"], "text", None)

    def forbidden(*args: Any) -> list[str]:
        raise AssertionError("rendered at the cap")

    monkeypatch.setattr(pdf, "worker_argv", forbidden)
    for entry in (document, picture):
        response = await attach(client, project_id, entry)
        assert response.status_code == 422
        assert detail_of(response)["error"] == "too_many_staged"
        blob_id = await blob_of(app, entry["latest"]["id"])
        assert not copies.copy_dir(data_dir, blob_id).exists()
    staged = await query(app, "SELECT COUNT(*) FROM attachments")
    assert staged == [(files_routes.STAGED_VERSION_ROWS_MAX,)]


async def test_the_staged_cap_is_checked_again_with_the_rows(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An attach that passed the early check while another filled the last
    slot is still refused."""
    await seed(app)
    project_id = await new_project(client)
    text = await upload(client, project_id, b"words", "t.txt")
    picture = await upload(client, project_id, png_bytes((30, 20)), "p.png")
    for _ in range(files_routes.STAGED_VERSION_ROWS_MAX - 1):
        await stage_row(app, text["latest"]["id"], "text", None)
    real = copies.ensure_image

    async def another_attach_first(*args: Any) -> Any:
        await stage_row(app, text["latest"]["id"], "text", None)
        return await real(*args)

    monkeypatch.setattr(copies, "ensure_image", another_attach_first)
    response = await attach(client, project_id, picture)
    assert response.status_code == 422
    assert detail_of(response)["error"] == "too_many_staged"
    assert await rows_of(app, picture["latest"]["id"]) == []


async def test_attaching_is_not_activity(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"words", "t.txt")
    await execute(app, "UPDATE projects SET updated_at = 'then'")
    await execute(app, "UPDATE project_entries SET updated_at = 'then'")
    assert (await attach(client, project_id, entry)).status_code == 201
    assert await query(app, "SELECT updated_at FROM projects") == [("then",)]
    assert await query(app, "SELECT updated_at FROM project_entries") == [("then",)]


async def test_the_log_line_names_ids_and_sizes_only(
    app: FastAPI, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"secret words", "private-name.md")
    with caplog.at_level(logging.INFO, logger="bungalow"):
        assert (await attach(client, project_id, entry)).status_code == 201
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("project attach")]
    assert lines == [
        (
            f"project attach uid=alice project={project_id} version={entry['latest']['id']}"
            " kind=text pages=0 bytes=12"
        )
    ]
    assert "private-name" not in caplog.text and "secret" not in caplog.text


# --- copies at attach time -----------------------------------------------------------


async def test_concurrent_attaches_of_one_pdf_render_once(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, simple_pdf(2), "d.pdf")
    spawns: list[str] = []
    slow_worker(monkeypatch, 0.4, spawns)
    first, second = await asyncio.gather(
        attach(client, project_id, entry), attach(client, project_id, entry)
    )
    assert (first.status_code, second.status_code) == (201, 201)
    assert len(spawns) == 1
    assert await query(app, "SELECT COUNT(*) FROM attachments WHERE kind = 'document'") == [(2,)]
    assert app.state.renditions == {}


async def test_an_attach_and_a_remake_of_one_blob_render_once(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, simple_pdf(2), "d.pdf")
    await execute(app, "UPDATE project_file_versions SET pdf_pages = 2")
    blob_id = await blob_of(app, entry["latest"]["id"])
    spawns: list[str] = []
    slow_worker(monkeypatch, 0.4, spawns)
    rows = [
        {
            "id": f"p{n}",
            "kind": "image",
            "source_id": "d",
            "page": n,
            "v_blob": blob_id,
            "copy_dim": 2048,
            "size": 1,
        }
        for n in (1, 2)
    ]
    attached, remade = await asyncio.gather(
        attach(client, project_id, entry),
        copies.remake(app, "alice", rows, min_free_bytes=0),
    )
    assert attached.status_code == 201, attached.text
    assert remade.missing_attachments == 0
    assert len(spawns) == 1


async def test_a_set_missing_a_page_or_its_meta_is_rendered_again(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    entry = await upload(client, project_id, simple_pdf(3), "d.pdf")
    assert (await attach(client, project_id, entry)).status_code == 201
    blob_id = await blob_of(app, entry["latest"]["id"])
    directory = copies.set_dir(data_dir, blob_id, 2048)
    spawns = spying_worker(monkeypatch)
    for broken in ("page-0002", "meta"):
        if broken == "meta":
            (directory / "meta.json").unlink()
        else:
            copies.page_file(data_dir, blob_id, 2048, 2).unlink()
        response = await attach(client, project_id, entry)
        assert response.status_code == 201, response.text
        assert len(response.json()["pages"]) == 3
        assert copies.complete_set(data_dir, blob_id, 2048, 3)
    assert spawns == ["strict", "strict"]


async def test_an_attach_over_empty_copies_writes_real_sizes(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty page and ``meta.json`` (a crash before their data reached
    the disk) are replaced by the render, never recorded as size 0."""
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    entry = await upload(client, project_id, simple_pdf(3), "d.pdf")
    assert (await attach(client, project_id, entry)).status_code == 201
    blob_id = await blob_of(app, entry["latest"]["id"])
    directory = copies.set_dir(data_dir, blob_id, 2048)
    (directory / "meta.json").write_bytes(b"")
    next(directory.glob("page-0002.*")).write_bytes(b"")
    spawns = spying_worker(monkeypatch)
    response = await attach(client, project_id, entry)
    assert response.status_code == 201, response.text
    assert spawns == ["strict"]
    ids = [page["id"] for page in response.json()["pages"]]
    rows = {row["id"]: row for row in await rows_of(app, entry["latest"]["id"])}
    for number, row_id in enumerate(ids, start=1):
        path = copies.page_file(data_dir, blob_id, 2048, number)
        assert path is not None
        assert rows[row_id]["size"] == path.stat().st_size > 0
    assert copies.complete_set(data_dir, blob_id, 2048, 3)


async def test_a_copy_gone_before_it_is_measured_is_made_again(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    entry = await upload(client, project_id, png_bytes((40, 40)), "p.png")
    assert (await attach(client, project_id, entry)).status_code == 201
    blob_id = await blob_of(app, entry["latest"]["id"])
    real = copies.image_file
    vanished: list[Path] = []

    def found_then_gone(data_dir: Path, blob: str, dim: object) -> Path | None:
        path = real(data_dir, blob, dim)
        if path is not None and not vanished:
            path.unlink()
            vanished.append(path)
        return path

    monkeypatch.setattr(copies, "image_file", found_then_gone)
    response = await attach(client, project_id, entry)
    assert response.status_code == 201, response.text
    assert vanished and real(data_dir, blob_id, 2048) is not None


async def test_a_version_hidden_before_the_rows_is_not_found(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, png_bytes(), "p.png")
    project_chat = await chat(client, project_id)
    real = copies.ensure_image

    async def then_hide(*args: Any) -> Any:
        result = await real(*args)
        await execute(app, "UPDATE project_file_versions SET hidden_at = 't'")
        return result

    monkeypatch.setattr(copies, "ensure_image", then_hide)
    response = await attach(client, project_id, entry)
    assert (response.status_code, response.json()) == (404, {"detail": "version not found"})
    await execute(app, "UPDATE project_file_versions SET hidden_at = NULL")
    monkeypatch.setattr(copies, "ensure_image", real)

    async def then_delete_chat(*args: Any) -> Any:
        await execute(app, "DELETE FROM conversations WHERE id = ?", project_chat)
        return await real(*args)

    blob_id = await blob_of(app, entry["latest"]["id"])
    with contextlib.suppress(FileNotFoundError):
        copies.image_file(app.state.settings.data_dir, blob_id, 2048).unlink()
    monkeypatch.setattr(copies, "ensure_image", then_delete_chat)
    response = await attach(client, project_id, entry, {"conversation_id": project_chat})
    assert (response.status_code, response.json()) == (404, {"detail": "conversation not found"})
    assert await query(app, "SELECT COUNT(*) FROM attachments") == [(0,)]


async def test_the_attach_render_stays_strict(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The attach itself stays strict: a stand-in pdfium counting more
    pages than the cap refuses there, naming its count."""
    await seed(app)
    await put_limits(client, pdf_max_pages=4)
    project_id = await new_project(client)
    entry = await upload(client, project_id, simple_pdf(4), "d.pdf")
    spawns: list[str] = []
    stand_in_worker(monkeypatch, 5, spawns)
    response = await attach(client, project_id, entry)
    assert detail_of(response)["pages"] == 5 and spawns == ["strict"]
