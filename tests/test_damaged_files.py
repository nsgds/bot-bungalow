"""A stored file whose bits changed on disk, in an encrypted project as in a
plain one: the chat it is attached to stays sendable, a search counts it, a
tool, the preview, an edit and a download say so; and a locked project is
still locked, never damaged."""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import as_user
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_encrypted_files import lock, new_chat, put_ok, raw_attach, rows, vault
from test_encrypted_projects import fast_kdf, https_client  # noqa: F401 (autouse)
from test_files_upload import execute
from test_tool_loop import answer, bodies, call, step

from bungalow import blobcrypt, crypto, filestore

ALICE = as_user("alice")


@pytest.fixture
async def web(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with await https_client(app) as client:
        yield client


def damage(path: Path) -> None:
    data = bytearray(path.read_bytes())
    data[-20] ^= 1
    path.write_bytes(bytes(data))


async def send(web: httpx.AsyncClient, chat: str, text: str, **body: Any) -> httpx.Response:
    return await web.post(
        f"/api/conversations/{chat}/messages", json={"content": text, **body}, headers=ALICE
    )


async def damaged_file(app: FastAPI, web: httpx.AsyncClient) -> tuple[str, str, str]:
    """A project with a damaged ``bad.txt`` beside a good file; → its id, the
    file's id, its version's path."""
    pid = await vault(app, web)
    await execute(app, "UPDATE model_settings SET tools = 1")
    await put_ok(web, pid, b"the needle is here\n", "good.txt")
    entry = await put_ok(web, pid, b"a needle here too\n" * 50, "bad.txt")
    ((blob,),) = await rows(
        app, "SELECT blob_id FROM project_file_versions WHERE id = ?", entry["latest"]["id"]
    )
    damage(filestore.blob_path(app.state.settings.data_dir, blob))
    return pid, entry["id"], entry["latest"]["id"]


async def test_a_chat_with_a_damaged_attachment_stays_sendable(
    app: FastAPI, web: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    pid = await vault(app, web)
    chat = await new_chat(web, pid)
    attached = (await raw_attach(web, pid, b"some words\n" * 40, "notes.txt")).json()
    assert (await send(web, chat, "read it", attachment_ids=[attached["id"]])).status_code == 201
    ((stored,),) = await rows(app, "SELECT stored_path FROM attachments")
    damage(app.state.settings.data_dir / stored)
    response = await send(web, chat, "and now?")
    assert response.status_code == 201, response.text
    told = json.dumps(bodies(fake_openai)[-1]["messages"], ensure_ascii=False)
    assert "[Attached file: notes.txt — no longer available]" in told
    assert "some words" not in told


async def test_tools_say_which_file_is_damaged_and_find_the_rest(
    app: FastAPI, web: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    pid, _, _ = await damaged_file(app, web)
    chat = await new_chat(web, pid)
    step(fake_openai, call("search_files", {"query": "needle"}, call_id="s1"))
    step(fake_openai, call("read_file", {"path": "bad.txt"}, call_id="r1"))
    edit = {"path": "bad.txt", "old_text": "needle", "new_text": "pin"}
    step(fake_openai, call("edit_file", edit, call_id="e1"))
    answer(fake_openai, "done")
    response = await send(web, chat, "look")
    assert response.status_code == 201, response.text
    search, read, edited = [m for m in response.json()["step_messages"] if m["role"] == "tool"]
    assert "good.txt" in search["content"] and "the needle is here" in search["content"]
    for told in (read, edited):
        assert "its stored copy is damaged" in told["content"]


async def test_the_page_is_told_too_and_a_locked_project_is_locked_not_damaged(
    app: FastAPI, web: httpx.AsyncClient
) -> None:
    pid, file_id, version = await damaged_file(app, web)
    base = f"/api/projects/{pid}/files/{file_id}"
    text = await web.get(f"{base}/versions/{version}/text", headers=ALICE)
    assert (text.status_code, text.json()["detail"]["error"]) == (422, "damaged")
    edited = await web.put(
        f"{base}/text", json={"text": "new", "base_version_id": version}, headers=ALICE
    )
    assert (edited.status_code, edited.json()["detail"]["error"]) == (422, "damaged")
    ((blob,),) = await rows(app, "SELECT blob_id FROM project_file_versions WHERE id = ?", version)
    path = filestore.blob_path(app.state.settings.data_dir, blob)
    path.write_bytes(b"cut")
    download = await web.get(f"{base}/versions/{version}/download", headers=ALICE)
    assert (download.status_code, download.json()["detail"]["error"]) == (422, "damaged")
    await lock(web, pid)
    for part in ("text", "download"):
        locked = await web.get(f"{base}/versions/{version}/{part}", headers=ALICE)
        assert locked.status_code == 423


def test_another_projects_file_is_damage_not_a_key_error(tmp_path: Path) -> None:
    path, key = tmp_path / "f", b"k" * 32
    blobcrypt.write_bytes(path, "one", b"words", project_key=key)
    assert blobcrypt.read_bytes(path, "one", project_key=key) == b"words"
    with pytest.raises(blobcrypt.DamagedFile, match="another project"):
        blobcrypt.read_bytes(path, "two", project_key=key)
    assert issubclass(blobcrypt.DamagedFile, crypto.CryptoError)
