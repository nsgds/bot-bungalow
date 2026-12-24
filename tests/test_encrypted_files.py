"""Encrypted projects (E2): files, folders, previews, attachments and tools,
with every byte on disk sealed and every name in the database sealed or
keyed; Lock answers 423 and ends a download; nothing readable reaches the
disk or /tmp (the canary run)."""

import asyncio
import logging
import os
import sys
import time
import urllib.parse
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from conftest import as_user, png_bytes, seed_model
from fastapi import FastAPI
from pdf_fixtures import simple_pdf
from starlette.requests import Request
from test_encrypted_projects import (  # noqa: F401 (fast_kdf: autouse)
    JSON,
    allow,
    create,
    fast_kdf,
    https_client,
    key_cookie,
)

from bungalow import attachments, blobcrypt, codec, filestore, keyring, pdf, serving, tools
from bungalow.db import connect, db_path

STREAM = {"Content-Type": "application/octet-stream", "X-Bungalow-Upload": "1"}
VISION = {"endpoint_id": "ep-1", "model": "test-model"}


@pytest.fixture
async def web(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with await https_client(app) as client:
        yield client


@pytest.fixture
def canary() -> str:
    return "canary-" + uuid.uuid4().hex


async def vault(app: FastAPI, web: httpx.AsyncClient) -> str:
    await allow(app, "alice")
    await seed_model(app, vision=True, context_length=65536, max_output_tokens=4096)
    response = await create(web)
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def put(
    web: httpx.AsyncClient, pid: str, data: bytes, name: str, **params: str
) -> httpx.Response:
    headers = as_user("alice") | STREAM | {"X-Bungalow-Filename": urllib.parse.quote(name, safe="")}
    return await web.post(
        f"/api/projects/{pid}/files", content=data, params=params, headers=headers
    )


async def put_ok(web: httpx.AsyncClient, pid: str, data: bytes, name: str) -> dict[str, Any]:
    response = await put(web, pid, data, name)
    assert response.status_code == 201, response.text
    return response.json()["entry"]


async def rows(app: FastAPI, sql: str, *params: Any) -> list[tuple[Any, ...]]:
    db = await connect(db_path(app.state.settings.data_dir))
    db.row_factory = None
    try:
        async with db.execute(sql, params) as cursor:
            return list(await cursor.fetchall())
    finally:
        await db.close()


def files_under(root: Path) -> list[Path]:
    return [Path(d) / f for d, _, names in os.walk(root) for f in names]


def assert_nowhere(app: FastAPI, *secrets: str) -> None:
    """No file under the data dir, and no recent file under /tmp, holds a secret."""
    since = time.time() - 600
    candidates = files_under(app.state.settings.data_dir)
    for path in files_under(Path("/tmp")):
        try:
            if path.stat().st_mtime >= since and path.is_file():
                candidates.append(path)
        except OSError:
            continue
    needles = [secret.encode() for secret in secrets]
    for path in candidates:
        try:
            data = path.read_bytes()
        except OSError:
            continue
        for needle in needles:
            assert needle not in data, path


def lock(web: httpx.AsyncClient, pid: str) -> Any:
    return web.post(f"/api/projects/{pid}/lock", headers=as_user("alice") | JSON)


async def test_files_are_sealed_on_disk_and_read_back(
    app: FastAPI, web: httpx.AsyncClient, canary: str
) -> None:
    pid = await vault(app, web)
    body = (canary + " ünï\n").encode() * 5000
    entry = await put_ok(web, pid, body, f"{canary}.txt")
    assert entry["name"] == f"{canary}.txt"
    stored = await rows(app, "SELECT name, name_key FROM project_entries WHERE id = ?", entry["id"])
    name, key = stored[0]
    assert crypto_sealed(name) and key.startswith("\x01")
    (sha,) = (await rows(app, "SELECT sha256 FROM file_blobs"))[0]
    assert sha.startswith("\x01")
    version = entry["latest"]["id"]
    base = f"/api/projects/{pid}/files/{entry['id']}/versions/{version}"
    download = await web.get(base + "/download", headers=as_user("alice"))
    assert download.status_code == 200 and download.content == body
    assert "etag" not in download.headers and "last-modified" not in download.headers
    ranged = await web.get(
        base + "/download", headers=as_user("alice") | {"Range": "bytes=70000-70009"}
    )
    assert ranged.status_code == 206 and ranged.content == body[70000:70010]
    assert ranged.headers["content-range"] == f"bytes 70000-70009/{len(body)}"
    tail = await web.get(base + "/download", headers=as_user("alice") | {"Range": "bytes=-5"})
    assert tail.status_code == 206 and tail.content == body[-5:]
    multi = await web.get(base + "/download", headers=as_user("alice") | {"Range": "bytes=0-1,5-6"})
    assert multi.status_code == 200 and multi.content == body
    beyond = await web.get(
        base + "/download", headers=as_user("alice") | {"Range": "bytes=999999999-"}
    )
    assert beyond.status_code == 416
    text = await web.get(base + "/text", headers=as_user("alice"))
    assert text.json()["text"].startswith(canary)
    listing = await web.get(f"/api/projects/{pid}/folders/root", headers=as_user("alice"))
    assert [e["name"] for e in listing.json()["entries"]] == [f"{canary}.txt"]
    assert_nowhere(app, canary)


def crypto_sealed(value: Any) -> bool:
    from bungalow import crypto

    return crypto.is_sealed(value)


async def test_names_compare_through_keys(app: FastAPI, web: httpx.AsyncClient) -> None:
    pid = await vault(app, web)
    await put_ok(web, pid, b"one", "Notes.md")
    clash = await put(web, pid, b"two", "notes.md")
    assert clash.status_code == 409 and clash.json()["detail"]["error"] == "name_conflict"
    kept = await put(web, pid, b"two", "notes.md", on_conflict="keep_both")
    assert kept.json()["entry"]["name"] == "notes (2).md"
    folder = await web.post(
        f"/api/projects/{pid}/folders", json={"name": "Ünï 😀"}, headers=as_user("alice") | JSON
    )
    assert folder.status_code == 201, folder.text
    folder_id = folder.json()["id"]
    again = await web.post(
        f"/api/projects/{pid}/folders", json={"name": "ünï 😀"}, headers=as_user("alice") | JSON
    )
    assert again.status_code == 409
    listing = await web.get(f"/api/projects/{pid}/folders/root", headers=as_user("alice"))
    names = [e["name"] for e in listing.json()["entries"]]
    assert names[0] == "Ünï 😀" and set(names) == {"Ünï 😀", "Notes.md", "notes (2).md"}
    plain_order = await plain_listing(app, web, ["Notes.md", "notes (2).md"], "Ünï 😀")
    assert names == plain_order
    entry_id = next(e["id"] for e in listing.json()["entries"] if e["name"] == "Notes.md")
    moved = await web.post(
        f"/api/projects/{pid}/entries/move",
        json={"ids": [entry_id], "to": folder_id},
        headers=as_user("alice") | JSON,
    )
    assert moved.status_code == 200 and moved.json()["moved"] == 1
    renamed = await web.put(
        f"/api/projects/{pid}/entries/{entry_id}",
        json={"name": "Plan.md"},
        headers=as_user("alice") | JSON,
    )
    assert renamed.json()["name"] == "Plan.md"
    for name, key in await rows(
        app, "SELECT name, name_key FROM project_entries WHERE project_id = ?", pid
    ):
        assert crypto_sealed(name) and key.startswith("\x01")


async def plain_listing(
    app: FastAPI, web: httpx.AsyncClient, files: list[str], folder: str
) -> list[str]:
    response = await web.post("/api/projects", json={"name": "Plain"}, headers=as_user("alice"))
    pid = response.json()["id"]
    for name in files:
        await put_ok(web, pid, b"x", name)
    await web.post(
        f"/api/projects/{pid}/folders", json={"name": folder}, headers=as_user("alice") | JSON
    )
    listing = await web.get(f"/api/projects/{pid}/folders/root", headers=as_user("alice"))
    return [e["name"] for e in listing.json()["entries"]]


async def test_locked_is_423_and_reads_need_the_key(app: FastAPI, web: httpx.AsyncClient) -> None:
    pid = await vault(app, web)
    entry = await put_ok(web, pid, b"secret", "s.txt")
    assert (await lock(web, pid)).status_code < 300
    for url in (
        f"/api/projects/{pid}/folders/root",
        f"/api/projects/{pid}/files/{entry['id']}/versions/{entry['latest']['id']}/download",
    ):
        response = await web.get(url, headers=as_user("alice"))
        assert response.status_code == 423, (url, response.text)
    assert (await put(web, pid, b"more", "m.txt")).status_code == 423


async def test_previews_and_renditions_are_sealed(
    app: FastAPI, web: httpx.AsyncClient, canary: str
) -> None:
    pid = await vault(app, web)
    image = await put_ok(web, pid, png_bytes((40, 30)), "p.png")
    base = f"/api/projects/{pid}/files/{image['id']}/versions/{image['latest']['id']}"
    shown = await web.get(base + "/image", headers=as_user("alice"))
    assert shown.status_code == 200 and shown.content.startswith(b"\x89PNG")
    document = await put_ok(web, pid, simple_pdf(2), "d.pdf")
    base = f"/api/projects/{pid}/files/{document['id']}/versions/{document['latest']['id']}"
    pages = await web.get(base + "/pages", headers=as_user("alice"))
    assert pages.status_code == 200, pages.text
    assert pages.json()["pages"] == 2
    page = await web.get(base + "/pages/1", headers=as_user("alice"))
    assert page.status_code == 200 and page.content[:4] in (b"\x89PNG", b"\xff\xd8\xff\xe0")
    root = app.state.settings.data_dir
    for path in files_under(root / "store") + files_under(root / "cache"):
        if path.name == "meta.json":
            continue
        assert path.read_bytes()[:3] == blobcrypt.MAGIC, path


async def test_hand_edit_writes_sealed(app: FastAPI, web: httpx.AsyncClient, canary: str) -> None:
    pid = await vault(app, web)
    entry = await put_ok(web, pid, b"first\n", "e.txt")
    response = await web.put(
        f"/api/projects/{pid}/files/{entry['id']}/text",
        json={"text": f"{canary}\n", "base_version_id": entry["latest"]["id"]},
        headers=as_user("alice") | JSON,
    )
    assert response.status_code == 201, response.text
    latest = response.json()["entry"]["latest"]["id"]
    text = await web.get(
        f"/api/projects/{pid}/files/{entry['id']}/versions/{latest}/text",
        headers=as_user("alice"),
    )
    assert text.json()["text"] == f"{canary}\n"
    assert_nowhere(app, canary)


async def raw_attach(web: httpx.AsyncClient, pid: str, data: bytes, name: str) -> httpx.Response:
    headers = (
        as_user("alice")
        | STREAM
        | {
            "X-Bungalow-Filename": urllib.parse.quote(name, safe=""),
            "X-Bungalow-Endpoint": "ep-1",
            "X-Bungalow-Model": "test-model",
        }
    )
    return await web.post(f"/api/projects/{pid}/attachments", content=data, headers=headers)


async def new_chat(web: httpx.AsyncClient, pid: str | None) -> str:
    body = dict(VISION) | ({"project_id": pid} if pid else {})
    response = await web.post("/api/conversations", json=body, headers=as_user("alice"))
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def test_own_attachments_are_sealed_and_claimed_only_here(
    app: FastAPI, web: httpx.AsyncClient, canary: str, fake_openai: Any
) -> None:
    pid = await vault(app, web)
    body = (canary + "\n").encode() * 4000
    text = await raw_attach(web, pid, body, f"{canary}.txt")
    assert text.status_code == 201, text.text
    assert text.json()["filename"] == f"{canary}.txt"
    picture = await raw_attach(web, pid, png_bytes((20, 20)), "pic.png")
    assert picture.status_code == 201, picture.text
    document = await raw_attach(web, pid, simple_pdf(2), "doc.pdf")
    assert document.status_code == 201, document.text
    assert len(document.json()["pages"]) == 2
    stored = await rows(app, "SELECT filename, sealed_for, stored_path FROM attachments")
    assert len(stored) == 5
    root = app.state.settings.data_dir
    for filename, sealed_for, stored_path in stored:
        assert crypto_sealed(filename) and sealed_for == pid
        assert (root / stored_path).read_bytes()[:3] == blobcrypt.MAGIC
    served = await web.get(f"/api/attachments/{text.json()['id']}", headers=as_user("alice"))
    assert served.status_code == 200 and served.content == body
    plain_chat = await new_chat(web, None)
    refused = await web.post(
        f"/api/conversations/{plain_chat}/messages",
        json={"content": "x", "attachment_ids": [text.json()["id"]]},
        headers=as_user("alice"),
    )
    assert refused.status_code == 404
    multipart = await web.post(
        "/api/attachments",
        files={"file": ("p.txt", b"plain", "text/plain")},
        data=VISION,
        headers=as_user("alice") | {"X-Bungalow-Upload": "1"},
    )
    assert multipart.status_code == 201, multipart.text
    chat = await new_chat(web, pid)
    mixed = await web.post(
        f"/api/conversations/{chat}/messages",
        json={"content": "x", "attachment_ids": [multipart.json()["id"]]},
        headers=as_user("alice"),
    )
    assert mixed.status_code == 404
    sent = await web.post(
        f"/api/conversations/{chat}/messages",
        json={"content": "see", "attachment_ids": [text.json()["id"], document.json()["id"]]},
        headers=as_user("alice"),
    )
    assert sent.status_code == 201, sent.text
    content = fake_openai.last_body()["messages"][-1]["content"]
    assert canary in content[0]["text"]
    assert [part["type"] for part in content[1:]] == ["image_url", "image_url"]
    assert_nowhere(app, canary)


async def test_names_only_in_failed_operations_leave_no_trace(
    app: FastAPI, web: httpx.AsyncClient, canary: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    pid = await vault(app, web)
    await put_ok(web, pid, b"one", f"{canary}-a.md")
    clash = await put(web, pid, b"two", f"{canary}-a.md")
    assert clash.status_code == 409
    folder = {"name": f"{canary}-dir"}
    url = f"/api/projects/{pid}/folders"
    assert (await web.post(url, json=folder, headers=as_user("alice") | JSON)).status_code == 201
    again = await web.post(url, json=folder, headers=as_user("alice") | JSON)
    assert again.status_code == 409
    await lock(web, pid)
    refused = await put(web, pid, canary.encode(), f"{canary}-locked.md")
    assert refused.status_code == 423
    assert_nowhere(app, canary)
    assert canary not in caplog.text
    assert pid in caplog.text, caplog.text[:500]


async def test_the_canary_search_finds_a_plain_file(
    app: FastAPI, web: httpx.AsyncClient, canary: str
) -> None:
    plain = await web.post("/api/projects", json={"name": "P"}, headers=as_user("alice"))
    await put_ok(web, plain.json()["id"], canary.encode(), "c.txt")
    with pytest.raises(AssertionError):
        assert_nowhere(app, canary)


async def test_plain_project_uses_the_plain_upload(app: FastAPI, web: httpx.AsyncClient) -> None:
    await vault(app, web)
    plain = await web.post("/api/projects", json={"name": "P"}, headers=as_user("alice"))
    response = await raw_attach(web, plain.json()["id"], b"x", "x.txt")
    assert response.json()["detail"] == {"error": "use_plain_upload"}


async def test_attach_from_a_file_seals_the_label(
    app: FastAPI, web: httpx.AsyncClient, canary: str
) -> None:
    pid = await vault(app, web)
    entry = await put_ok(web, pid, png_bytes((30, 30)), f"{canary}.png")
    chat = await new_chat(web, pid)
    response = await web.post(
        f"/api/projects/{pid}/files/{entry['id']}/versions/{entry['latest']['id']}/attach",
        json={"conversation_id": chat},
        headers=as_user("alice") | JSON,
    )
    assert response.status_code == 201, response.text
    ((filename, sealed_for),) = await rows(app, "SELECT filename, sealed_for FROM attachments")
    assert crypto_sealed(filename) and sealed_for == pid
    served = await web.get(f"/api/attachments/{response.json()['id']}", headers=as_user("alice"))
    assert served.status_code == 200 and served.content.startswith(b"\x89PNG")
    sent = await web.post(
        f"/api/conversations/{chat}/messages",
        json={"content": "look", "attachment_ids": [response.json()["id"]]},
        headers=as_user("alice"),
    )
    assert sent.status_code == 201, sent.text
    assert_nowhere(app, canary)


def test_tools_with_mail_are_offered_in_an_encrypted_project() -> None:
    codec.mark_encrypted("enc-tools")
    row = {"tools": 1, "vision": 0, "tool_pictures": 0}
    names = {
        item["function"]["name"]
        for item in tools.offered({"project_id": "enc-tools"}, row, usage=True) or []
    }
    assert tools.WRITE_FILE in names and tools.READ_FILE in names
    assert set(tools.MESSAGE_TOOL_NAMES) <= names


async def test_lock_mid_download_ends_it(app: FastAPI, web: httpx.AsyncClient) -> None:
    pid = await vault(app, web)
    body = os.urandom(blobcrypt.CHUNK * 6)
    await put_ok(web, pid, body, "big.bin")
    ((blob_id,),) = await rows(app, "SELECT id FROM file_blobs")
    path = filestore.blob_path(app.state.settings.data_dir, blob_id)
    token = keyring.open_scope()
    try:
        keyring.bind("alice", {keyring.COOKIE_PREFIX + pid: key_cookie(web, pid)}, refresh=False)
        request = Request({"type": "http", "method": "GET", "headers": [], "query_string": b""})
        response = serving.file_response(
            request, path, pid, media_type="application/octet-stream", headers={}
        )
        assert int(response.headers["content-length"]) == len(body)
        received = 0
        with pytest.raises(keyring.ProjectLocked):
            async for chunk in response.body_iterator:
                received += len(chunk)
                keyring.keyring.lock(pid)
        assert received == blobcrypt.CHUNK
    finally:
        keyring.close_scope(token)


async def test_lock_mid_download_ends_quietly(
    app: FastAPI, web: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    pid = await vault(app, web)
    await put_ok(web, pid, os.urandom(blobcrypt.CHUNK * 4), "big.bin")
    ((blob_id,),) = await rows(app, "SELECT id FROM file_blobs")
    path = filestore.blob_path(app.state.settings.data_dir, blob_id)
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if message.get("body"):
            keyring.keyring.lock(pid)

    async def receive() -> dict[str, Any]:
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "GET", "headers": [], "query_string": b""}
    token = keyring.open_scope()
    try:
        keyring.bind("alice", {keyring.COOKIE_PREFIX + pid: key_cookie(web, pid)}, refresh=False)
        response = serving.file_response(
            Request(scope), path, pid, media_type="application/octet-stream", headers={}
        )
        with caplog.at_level(logging.INFO, logger="bungalow.serving"):
            await response(scope, receive, send)
    finally:
        keyring.close_scope(token)
    bodies = [m for m in sent if m["type"] == "http.response.body"]
    assert len(bodies) == 1 and len(bodies[0]["body"]) == blobcrypt.CHUNK
    assert bodies[0]["more_body"] is True
    assert "download ended: project locked" in caplog.text


async def test_a_suffix_range_of_an_empty_file_is_416(
    app: FastAPI, web: httpx.AsyncClient, tmp_path: Path
) -> None:
    pid = await vault(app, web)
    entry = await put_ok(web, pid, b"", "empty.txt")
    base = f"/api/projects/{pid}/files/{entry['id']}/versions/{entry['latest']['id']}"
    sealed = await web.get(base + "/download", headers=as_user("alice") | {"Range": "bytes=-5"})
    assert sealed.status_code == 416
    assert sealed.headers["content-range"] == "bytes */0"
    plain_app = FastAPI()
    empty = tmp_path / "empty"
    empty.write_bytes(b"")

    @plain_app.get("/f")
    async def plain(request: Request) -> Any:
        return serving.file_response(request, empty, None, media_type="text/plain", headers={})

    transport = httpx.ASGITransport(app=plain_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        answer = await client.get("/f", headers={"Range": "bytes=-5"})
    assert answer.status_code == 416


async def test_a_proposal_reads_the_sealed_file(app: FastAPI, web: httpx.AsyncClient) -> None:
    from bungalow.routes import proposals

    pid = await vault(app, web)
    await put_ok(web, pid, "plan line 1\nlíne 2\n".encode(), "plan.md")
    ((blob_id,),) = await rows(app, "SELECT id FROM file_blobs")
    ctx = SimpleNamespace(data_dir=app.state.settings.data_dir, project_id=pid)
    version = {"blob_id": blob_id, "text_encoding": "utf-8"}
    token = keyring.open_scope()
    try:
        keyring.bind("alice", {keyring.COOKIE_PREFIX + pid: key_cookie(web, pid)}, refresh=False)
        assert await proposals._text(ctx, version) == ("plan line 1\nlíne 2\n", False)
    finally:
        keyring.close_scope(token)


async def test_background_work_keeps_its_key_and_releases_it(
    app: FastAPI, web: httpx.AsyncClient
) -> None:
    pid = await vault(app, web)
    document = await put_ok(web, pid, simple_pdf(1), "d.pdf")
    base = f"/api/projects/{pid}/files/{document['id']}/versions/{document['latest']['id']}"
    pages = await web.get(base + "/pages", headers=as_user("alice"))
    assert pages.status_code == 200, pages.text
    await asyncio.sleep(0)
    assert not app.state.renditions
    assert keyring.current() is None or not keyring.current().leases


async def test_delete_a_locked_project_removes_its_files(
    app: FastAPI, web: httpx.AsyncClient
) -> None:
    pid = await vault(app, web)
    await put_ok(web, pid, b"secret", "s.txt")
    attached = await raw_attach(web, pid, b"note", "n.txt")
    assert attached.status_code == 201
    await lock(web, pid)
    response = await web.delete(f"/api/projects/{pid}", headers=as_user("alice") | JSON)
    assert response.status_code in (200, 204), response.text
    assert await rows(app, "SELECT COUNT(*) FROM attachments") == [(0,)]
    assert await rows(app, "SELECT COUNT(*) FROM file_blobs") == [(0,)]
    root = app.state.settings.data_dir
    assert not [p for p in files_under(root / "attachments") if p.is_file()]


async def test_janitors_run_with_a_locked_project(app: FastAPI, web: httpx.AsyncClient) -> None:
    pid = await vault(app, web)
    await put_ok(web, pid, b"secret", "s.txt")
    await lock(web, pid)
    data_dir = app.state.settings.data_dir
    assert filestore.evict_cache(data_dir) >= 0
    db = await connect(db_path(data_dir))
    try:
        await filestore.rowless_blobs(db, data_dir, frozenset(), time.time())
    finally:
        await db.close()


async def test_file_tools_work_in_an_encrypted_chat(
    app: FastAPI, web: httpx.AsyncClient, canary: str, fake_openai: Any
) -> None:
    from test_tool_loop import answer, call, step

    pid = await vault(app, web)
    await put_ok(web, pid, b"".join(f"plan line {n}\n".encode() for n in range(1, 41)), "plan.md")
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("UPDATE model_settings SET tools = 1")
        await db.commit()
    finally:
        await db.close()
    chat = await new_chat(web, pid)
    offered = fake_openai
    step(
        offered,
        call("write_file", {"path": f"out/{canary}.md", "content": f"{canary}\n"}, call_id="w"),
    )
    step(offered, call("read_file", {"path": "plan.md"}, call_id="r"))
    step(offered, call("search_files", {"query": "line 7"}, call_id="s"))
    step(
        offered,
        call(
            "edit_file",
            {"path": "plan.md", "old_text": "plan line 1\n", "new_text": "PLAN LINE 1\n"},
            call_id="e",
        ),
    )
    answer(offered, "done")
    response = await web.post(
        f"/api/conversations/{chat}/messages",
        json={"content": "work on my files"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201, response.text
    names = {item["function"]["name"] for item in fake_openai.last_body().get("tools", [])}
    assert "write_file" in names and set(tools.MESSAGE_TOOL_NAMES) <= names
    statuses = await rows(
        app,
        "SELECT tool_name, tool_status FROM messages WHERE conversation_id = ? AND role = 'tool'"
        " ORDER BY created_at",
        chat,
    )
    assert statuses == [
        ("write_file", "ok"),
        ("read_file", "ok"),
        ("search_files", "ok"),
        ("edit_file", "ok"),
    ]
    listing = await web.get(f"/api/projects/{pid}/folders", headers=as_user("alice"))
    assert [f["name"] for f in listing.json()["folders"]] == ["out"]
    for name, key in await rows(app, "SELECT name, name_key FROM project_entries"):
        assert crypto_sealed(name) and key.startswith("\x01")
    undo = await web.get(f"/api/conversations/{chat}", headers=as_user("alice"))
    assert undo.status_code == 200
    assert_nowhere(app, canary)


async def test_a_render_child_killed_mid_page_leaves_nothing(
    app: FastAPI,
    web: httpx.AsyncClient,
    canary: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pid = await vault(app, web)
    script = (
        "import os, signal, sys; from pathlib import Path\n"
        "Path(sys.argv[1], 'page-0001.png').write_bytes(sys.argv[2].encode() * 100)\n"
        "os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    monkeypatch.setattr(
        pdf,
        "worker_argv",
        lambda source, out_dir, *a, **k: [sys.executable, "-c", script, str(out_dir), canary],
    )
    with caplog.at_level(logging.WARNING, logger="bungalow"):
        refused = await raw_attach(web, pid, simple_pdf(1), "doc.pdf")
    assert refused.status_code in (400, 413, 415, 422), refused.text
    assert "pdf worker exited -9" in caplog.text
    assert await rows(app, "SELECT count(*) FROM attachments") == [(0,)]
    root = attachments.attachments_root(app.state.settings.data_dir)
    assert not [p for p in root.rglob("*") if p.is_file() or p.name.startswith(".tmp-")]
    assert_nowhere(app, canary)


def test_an_aborted_sealed_write_leaves_no_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(path: Path, project_id: str, data: bytes) -> None:
        path.write_bytes(b"half")
        raise OSError("disk went away")

    monkeypatch.setattr(blobcrypt, "write_bytes", broken)
    with pytest.raises(OSError, match="disk went away"):
        attachments.write_file(tmp_path, "attachments/alice/a.pdf", b"data", "enc-pid")
    assert list((tmp_path / "attachments" / "alice").iterdir()) == []
