"""M8.6: PDF attachments for vision models, rendered to page images by a
limited child process. Through the HTTP surface: the document row plus one
image row per page (``source_id``/``page``, files durable, order kept), the
refusals before anything is stored (no vision, a password, an unrenderable
file, the page cap, the token gate, a worker that hangs or dies), a send
naming the document alone and linking its pages — the history carrying one
image part per page and never the PDF — the detail rows, Undo returning the
document with its pages and re-linking on the next send, the janitor
sweeping pages with the rest, and the download of the original."""

import io
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import UPLOAD_HEADERS, as_user, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from pdf_fixtures import encrypted_pdf, image_pdf, simple_pdf
from PIL import Image

from bungalow import attachments, pdf
from bungalow.db import connect, db_path

VISION = {"endpoint_id": "ep-1", "model": "test-model"}
BLIND = {"endpoint_id": "ep-2", "model": "blind-model"}
CAP = 20  # the shipped default of Settings.pdf_max_pages (test_config pins the env read)


async def seed(app: FastAPI, **vision_overrides: Any) -> None:
    await seed_model(app, vision=True, **vision_overrides)
    await seed_model(app, endpoint_id="ep-2", model="blind-model", vision=False)


async def upload_pdf(
    client: httpx.AsyncClient,
    data: bytes,
    *,
    filename: str = "report.pdf",
    uid: str = "alice",
    target: dict[str, str] = VISION,
) -> httpx.Response:
    return await client.post(
        "/api/attachments",
        files={"file": (filename, data, "application/pdf")},
        data=target,
        headers=as_user(uid) | UPLOAD_HEADERS,
    )


async def rows(app: FastAPI, sql: str, *params: Any) -> list[dict[str, Any]]:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute(sql, params)
        return [dict(row) for row in await cursor.fetchall()]
    finally:
        await db.close()


def stored_files(app: FastAPI) -> list[Path]:
    root = attachments.attachments_root(app.state.settings.data_dir)
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


async def new_conversation(client: httpx.AsyncClient, uid: str = "alice") -> str:
    response = await client.post("/api/conversations", json=VISION, headers=as_user(uid))
    assert response.status_code == 201
    return response.json()["id"]


async def send(
    client: httpx.AsyncClient, conversation_id: str, content: str, ids: list[str]
) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": content, "attachment_ids": ids, "stream": False},
        headers=as_user("alice"),
    )


# --- upload ------------------------------------------------------------------


async def test_a_pdf_becomes_a_document_row_plus_one_image_row_per_page(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    response = await upload_pdf(client, simple_pdf(3))
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["kind"] == "document"
    assert body["mime"] == "application/pdf"
    assert body["filename"] == "report.pdf"
    assert body["token_estimate"] == 3 * attachments.IMAGE_TOKEN_ESTIMATE
    assert body["source_id"] is None and body["page"] is None
    assert [p["page"] for p in body["pages"]] == [1, 2, 3]
    assert body["project"] is None
    document = (await rows(app, "SELECT * FROM attachments WHERE id = ?", body["id"]))[0]
    assert document["kind"] == "document" and document["message_id"] is None
    assert document["stored_path"].endswith(".pdf")
    pages = await rows(
        app, "SELECT * FROM attachments WHERE source_id = ? ORDER BY page", body["id"]
    )
    assert [p["id"] for p in pages] == [p["id"] for p in body["pages"]]
    assert {p["kind"] for p in pages} == {"image"}
    assert {p["mime"] for p in pages} == {"image/png"}
    assert [p["filename"] for p in pages] == ["report p1.png", "report p2.png", "report p3.png"]
    assert {p["token_estimate"] for p in pages} == {attachments.IMAGE_TOKEN_ESTIMATE}
    assert {p["message_id"] for p in pages} == {None}
    # Files: the original plus three PNGs, each a rendered Letter page at
    # the configured long side (2048 by default here).
    files = stored_files(app)
    assert len(files) == 4
    for page in pages:
        path = attachments.stored_file(app.state.settings.data_dir, page["stored_path"])
        image = Image.open(path)
        assert max(image.size) == app.state.settings.max_image_dim
        assert image.size[0] < image.size[1]  # portrait
    # The original is served for download, never inline.
    fetched = await client.get(f"/api/attachments/{body['id']}", headers=as_user("alice"))
    assert fetched.status_code == 200
    assert fetched.headers["content-type"].startswith("application/pdf")
    assert fetched.headers["content-disposition"].startswith("attachment")
    assert fetched.content == simple_pdf(3)
    # A page is an image like any other.
    fetched = await client.get(f"/api/attachments/{pages[0]['id']}", headers=as_user("alice"))
    assert fetched.headers["content-type"] == "image/png"
    assert fetched.headers["content-disposition"].startswith("inline")


async def test_refusals_store_nothing(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    cases: list[tuple[bytes, dict[str, str], int, str]] = [
        (simple_pdf(1), BLIND, 422, "can't read PDF pages"),
        (encrypted_pdf(), VISION, 415, "needs a password"),
        (b"%PDF-1.4\nnot a document at all", VISION, 415, "could not be rendered"),
        (simple_pdf(CAP + 1), VISION, 413, f"more than {CAP} pages"),
    ]
    for data, target, status, needle in cases:
        response = await upload_pdf(client, data, target=target)
        assert response.status_code == status, (needle, response.text)
        assert needle in response.json()["detail"]
    # A worker that hangs (a stand-in that sleeps) is killed at the timeout
    # and reads as unrenderable; one that dies likewise.
    monkeypatch.setattr(pdf, "worker_argv", lambda *a: ["sleep", "30"])
    monkeypatch.setattr(pdf, "RENDER_TIMEOUT_S", 0.3)
    response = await upload_pdf(client, simple_pdf(1))
    assert response.status_code == 415 and "could not be rendered" in response.json()["detail"]
    monkeypatch.setattr(pdf, "worker_argv", lambda *a: ["sh", "-c", "exit 3"])
    response = await upload_pdf(client, simple_pdf(1))
    assert response.status_code == 415
    assert await rows(app, "SELECT id FROM attachments") == []
    assert stored_files(app) == []


async def test_the_page_cap_admits_exactly_the_cap_on_a_wide_model(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app, context_length=131072, max_output_tokens=4096)
    response = await upload_pdf(client, simple_pdf(CAP))
    assert response.status_code == 201, response.text
    assert len(response.json()["pages"]) == CAP
    assert (await upload_pdf(client, simple_pdf(CAP + 1))).status_code == 413


async def test_pages_come_back_in_order_and_distinct() -> None:
    three = await pdf.render_pages(simple_pdf(3), max_dim=256, max_pages=CAP)
    one = await pdf.render_pages(simple_pdf(1), max_dim=256, max_pages=CAP)
    assert len({page.data for page in three}) == 3  # "Page 1/2/3" differ
    assert three[0].data == one[0].data  # the first page IS page 1


async def test_renders_are_bounded_app_wide(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two users, a worker that takes 0.4 s, `RENDER_CONCURRENCY` forced to 1:
    the uploads serialise (≥ 0.8 s); at 2 they overlap (< 0.8 s)."""
    import asyncio
    import time

    await seed(app)
    real = pdf.worker_argv

    def slow(source: Path, out_dir: Path, max_dim: int, max_pages: int, *mode: Any) -> list[str]:
        argv = real(source, out_dir, max_dim, max_pages, *mode)
        return ["sh", "-c", "sleep 0.4; exec \"$@\"", "sh", *argv]

    monkeypatch.setattr(pdf, "worker_argv", slow)
    monkeypatch.setattr(pdf, "RENDER_CONCURRENCY", 1)
    app.state.render_gate = None
    start = time.monotonic()
    a, b = await asyncio.gather(
        upload_pdf(client, simple_pdf(1), uid="alice"), upload_pdf(client, simple_pdf(1), uid="bob")
    )
    assert a.status_code == 201 and b.status_code == 201
    serial = time.monotonic() - start
    assert serial >= 0.8, serial
    monkeypatch.setattr(pdf, "RENDER_CONCURRENCY", 2)
    app.state.render_gate = None
    start = time.monotonic()
    await asyncio.gather(
        upload_pdf(client, simple_pdf(1), uid="alice"), upload_pdf(client, simple_pdf(1), uid="bob")
    )
    assert time.monotonic() - start < 0.8


async def test_render_timeout_uses_the_module_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """``render_pages`` reads ``RENDER_TIMEOUT_S`` at call time, so the route
    (which passes nothing) honours a patched value — the case above relies
    on it."""
    monkeypatch.setattr(pdf, "worker_argv", lambda *a: ["sleep", "30"])
    monkeypatch.setattr(pdf, "RENDER_TIMEOUT_S", 0.2)
    with pytest.raises(pdf.PdfRefused) as caught:
        await pdf.render_pages(simple_pdf(1), max_dim=64, max_pages=CAP)
    assert caught.value.code == "unreadable"


async def test_the_token_gate_charges_a_page_as_an_image(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    # Room for two pages, not three: 4096 − (1024 + margin) ≈ 2816 tokens.
    await seed(app, context_length=4096, max_output_tokens=1024)
    assert (await upload_pdf(client, simple_pdf(2))).status_code == 201
    response = await upload_pdf(client, simple_pdf(3))
    assert response.status_code == 422
    assert "3 pages are about 3072 tokens" in response.json()["detail"]
    assert len(await rows(app, "SELECT id FROM attachments")) == 3  # the first upload only


# --- send, history, detail, undo ----------------------------------------------


async def test_a_send_names_the_document_and_links_its_pages_as_image_parts(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    body = (await upload_pdf(client, simple_pdf(2))).json()
    conversation_id = await new_conversation(client)
    response = await send(client, conversation_id, "Summarise", [body["id"]])
    assert response.status_code == 201, response.text
    # Upstream: a text part then one image part per page, in order; the PDF
    # itself is never sent.
    sent = fake_openai.last_body()["messages"][-1]
    assert sent["role"] == "user"
    parts = sent["content"]
    assert parts[0] == {"type": "text", "text": "Summarise"}
    assert [p["type"] for p in parts[1:]] == ["image_url", "image_url"]
    assert all(p["image_url"]["url"].startswith("data:image/png;base64,") for p in parts[1:])
    # Linked together: the document and both pages belong to the message.
    message_id = response.json()["user_message"]["id"]
    linked = await rows(
        app, "SELECT id, kind, source_id, page FROM attachments WHERE message_id = ?"
        " ORDER BY created_at, rowid", message_id
    )
    assert [(r["kind"], r["source_id"], r["page"]) for r in linked] == [
        ("document", None, None),
        ("image", body["id"], 1),
        ("image", body["id"], 2),
    ]
    # The detail carries the same rows, pages pointing at their document.
    detail = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    listed = detail.json()["messages"][0]["attachments"]
    assert [(a["kind"], a["source_id"], a["page"]) for a in listed] == [
        ("document", None, None),
        ("image", body["id"], 1),
        ("image", body["id"], 2),
    ]
    # Naming a page id directly is refused: the pages are linked already.
    again = await send(client, conversation_id, "again", [body["pages"][0]["id"]])
    assert again.status_code == 404


async def test_a_document_named_with_one_of_its_pages_links_each_once(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    body = (await upload_pdf(client, simple_pdf(2))).json()
    conversation_id = await new_conversation(client)
    response = await send(
        client, conversation_id, "both", [body["id"], body["pages"][1]["id"]]
    )
    assert response.status_code == 201, response.text
    linked = await rows(app, "SELECT id FROM attachments WHERE message_id IS NOT NULL")
    assert len(linked) == 3
    parts = fake_openai.last_body()["messages"][-1]["content"]
    assert [p["type"] for p in parts] == ["text", "image_url", "image_url"]


async def test_a_page_named_without_its_document_is_refused(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """M8.13: pages ride with their PDF; a page alone would leave the
    document unlinked for the janitor and an Undo with nothing to return."""
    await seed(app)
    body = (await upload_pdf(client, simple_pdf(2))).json()
    conversation_id = await new_conversation(client)
    response = await send(client, conversation_id, "one page", [body["pages"][0]["id"]])
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error"] == "page_without_document"
    linked = await rows(app, "SELECT id FROM attachments WHERE message_id IS NOT NULL")
    assert linked == []
    # Named with its document (in any order), the same page is fine.
    response = await send(
        client, conversation_id, "both", [body["pages"][0]["id"], body["id"]]
    )
    assert response.status_code == 201, response.text


async def test_a_model_that_lost_vision_gets_one_note_for_the_pdf(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    body = (await upload_pdf(client, simple_pdf(3))).json()
    conversation_id = await new_conversation(client)
    assert (await send(client, conversation_id, "read", [body["id"]])).status_code == 201
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("UPDATE model_settings SET vision = 0 WHERE model = 'test-model'")
        await db.commit()
    finally:
        await db.close()
    assert (await send(client, conversation_id, "and now?", [])).status_code == 201
    history = fake_openai.last_body()["messages"]
    first = history[0]["content"]
    assert isinstance(first, str)
    assert first.count("[PDF omitted") == 1
    assert "[image omitted" not in first


async def test_a_page_heavy_with_pixels_is_stored_as_jpeg(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    body = (await upload_pdf(client, image_pdf(), filename="scan.pdf")).json()
    pages = await rows(app, "SELECT * FROM attachments WHERE source_id = ?", body["id"])
    assert len(pages) == 1
    assert pages[0]["mime"] == "image/jpeg"
    assert pages[0]["filename"] == "scan p1.jpg"
    assert pages[0]["stored_path"].endswith(".jpg")
    stored = attachments.stored_file(app.state.settings.data_dir, pages[0]["stored_path"])
    image = Image.open(stored)
    assert image.format == "JPEG"
    assert max(image.size) == app.state.settings.max_image_dim
    # A text page stays a PNG, and is far smaller than its JPEG would be.
    text_body = (await upload_pdf(client, simple_pdf(1))).json()
    text_pages = await rows(app, "SELECT * FROM attachments WHERE source_id = ?", text_body["id"])
    text_page = text_pages[0]
    assert text_page["mime"] == "image/png"
    assert text_page["size"] < 100_000 < pages[0]["size"]


async def test_undo_returns_the_document_with_its_pages_and_a_resend_relinks_them(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed(app)
    body = (await upload_pdf(client, simple_pdf(2))).json()
    conversation_id = await new_conversation(client)
    first = await send(client, conversation_id, "Look", [body["id"]])
    assert first.status_code == 201
    response = await client.post(
        f"/api/conversations/{conversation_id}/undo",
        json=None,
        headers=as_user("alice") | {"Content-Type": "application/json"},
    )
    assert response.status_code == 200, response.text
    undone = response.json()
    assert undone["draft"] == "Look"
    assert undone["attachment_ids"] == [body["id"]]  # the document alone
    assert len(undone["attachments"]) == 1
    returned = undone["attachments"][0]
    assert returned["kind"] == "document"
    assert returned["token_estimate"] == 2 * attachments.IMAGE_TOKEN_ESTIMATE
    assert [p["page"] for p in returned["pages"]] == [1, 2]
    assert {p["id"] for p in returned["pages"]} == {p["id"] for p in body["pages"]}
    # Everything is unlinked again and re-links on the next send.
    assert await rows(app, "SELECT id FROM attachments WHERE message_id IS NOT NULL") == []
    second = await send(client, conversation_id, "Look again", [body["id"]])
    assert second.status_code == 201
    linked = await rows(app, "SELECT kind FROM attachments WHERE message_id IS NOT NULL")
    assert sorted(r["kind"] for r in linked) == ["document", "image", "image"]
    parts = fake_openai.last_body()["messages"][-1]["content"]
    assert [p["type"] for p in parts] == ["text", "image_url", "image_url"]


async def test_the_janitor_sweeps_pages_with_their_document(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    body = (await upload_pdf(client, simple_pdf(2))).json()
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(
            "UPDATE attachments SET created_at = '2000-01-01T00:00:00.000000+00:00'"
        )
        await db.commit()
        removed = await attachments.sweep_orphans(db, app.state.settings.data_dir)
    finally:
        await db.close()
    assert removed["count"] == 3
    assert await rows(app, "SELECT id FROM attachments") == []
    assert stored_files(app) == []
    assert body["pages"]


def test_the_worker_renders_a_hostile_page_box_at_the_cap() -> None:
    """A 200000 pt square page (pdfium would otherwise be asked for a
    bitmap of billions of pixels) renders at max_dim because the scale is
    ours; pypdfium2 is exercised in-process here on purpose."""
    import asyncio

    huge = simple_pdf(1, size=(200000, 200000))
    pages = asyncio.run(pdf.render_pages(huge, max_dim=64, max_pages=CAP))
    image = Image.open(io.BytesIO(pages[0].data))
    assert image.size == (64, 64)
    assert pages[0].mime == "image/png"


def test_the_render_budget_follows_the_page_cap() -> None:
    """M8.11: 0.3 CPU seconds per allowed page with a 20 s floor — the 64-page
    ceiling of a 4 GiB container gets 20, the 200-page hard cap 60 (a
    dense 200-page document was killed under a flat 20) — and the wall
    clock is twice the CPU budget unless a test pins it."""
    assert pdf.cpu_budget(20) == 20
    assert pdf.cpu_budget(64) == 20
    assert pdf.cpu_budget(200) == 60
    assert pdf.wall_budget(64) == 40.0
    assert pdf.wall_budget(200) == 120.0
