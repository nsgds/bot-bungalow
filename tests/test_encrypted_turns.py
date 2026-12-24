"""Tool turns that change files in an encrypted project, taken back as in a
plain one: Undo of a reply that edited a file and made one in a folder it
made, and a turn cut off after its step (a kill), reverted at unlock."""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from conftest import as_user, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_encrypted_files import crypto_sealed, put_ok, rows
from test_encrypted_projects import (  # noqa: F401 (fast_kdf: autouse)
    JSON,
    PASSWORD,
    allow,
    create,
    fast_kdf,
    https_client,
    new_chat,
)
from test_files_upload import execute
from test_tool_loop import PLAN, answer, call, send, step

from bungalow import keyring


@pytest.fixture
async def web(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with await https_client(app) as client:
        yield client


EDIT = {"path": "plan.md", "old_text": "plan line 1\n", "new_text": "PLAN ONE\n"}


async def written_turn(
    app: FastAPI, web: httpx.AsyncClient, fake: FakeOpenAI
) -> tuple[str, str, dict[str, Any]]:
    """An encrypted project's chat whose last turn edited plan.md and made
    notes/new.md (the folder too)."""
    await allow(app, "alice")
    await seed_model(app, context_length=65536, max_output_tokens=4096)
    await execute(app, "UPDATE model_settings SET tools = 1")
    pid = (await create(web)).json()["id"]
    await put_ok(web, pid, PLAN.encode(), "plan.md")
    chat = await new_chat(web, pid)
    step(
        fake,
        call("edit_file", EDIT, call_id="e1"),
        call("write_file", {"path": "notes/new.md", "content": "fresh\n"}, index=1, call_id="w1"),
    )
    answer(fake, "done both")
    response = await send(web, chat, "change things")
    assert response.status_code == 201, response.text
    return pid, chat, response.json()


async def listing(web: httpx.AsyncClient, pid: str) -> list[str]:
    found = await web.get(f"/api/projects/{pid}/folders/root", headers=as_user("alice"))
    assert found.status_code == 200, found.text
    return sorted(entry["name"] for entry in found.json()["entries"])


async def plan_text(web: httpx.AsyncClient, pid: str) -> str:
    found = await web.get(f"/api/projects/{pid}/folders/root", headers=as_user("alice"))
    (plan,) = [e for e in found.json()["entries"] if e["name"] == "plan.md"]
    version = plan["latest"]["id"]
    text = await web.get(
        f"/api/projects/{pid}/files/{plan['id']}/versions/{version}/text",
        headers=as_user("alice"),
    )
    return text.json()["text"]


async def test_undo_takes_back_the_files_and_the_folder_the_reply_made(
    app: FastAPI, web: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    pid, chat, body = await written_turn(app, web, fake_openai)
    assert await listing(web, pid) == ["notes", "plan.md"]
    assert (await plan_text(web, pid)).startswith("PLAN ONE\n")
    preview = await web.get(f"/api/conversations/{chat}/file-changes", headers=as_user("alice"))
    assert [f["outcome"] for f in preview.json()["files"]] == ["remove", "undo"]
    undone = await web.post(
        f"/api/conversations/{chat}/undo",
        json={
            "user_id": body["turn_id"],
            "reply_id": body["assistant_message"]["id"],
            "files": preview.json()["digest"],
        },
        headers=as_user("alice") | JSON,
    )
    assert undone.status_code == 200, undone.text
    assert undone.json()["draft"] == "change things"
    assert await listing(web, pid) == ["plan.md"]
    assert await plan_text(web, pid) == PLAN
    assert await rows(app, "SELECT count(*) FROM project_entries WHERE kind = 'folder'") == [(0,)]
    for (name,) in await rows(app, "SELECT name FROM project_entries"):
        assert crypto_sealed(name)


async def test_a_turn_cut_off_after_its_step_is_reverted_at_unlock(
    app: FastAPI, web: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    pid, chat, body = await written_turn(app, web, fake_openai)
    await execute(app, "DELETE FROM messages WHERE id = ?", body["assistant_message"]["id"])
    locked = await web.post(f"/api/projects/{pid}/lock", headers=as_user("alice") | JSON)
    assert locked.status_code == 204
    assert not keyring.has_key(pid)
    assert await rows(app, "SELECT count(*) FROM project_entries") == [(3,)]
    unlocked = await web.post(
        f"/api/projects/{pid}/unlock", json={"password": PASSWORD}, headers=as_user("alice")
    )
    assert unlocked.status_code == 200, unlocked.text
    detail = (await web.get(f"/api/conversations/{chat}", headers=as_user("alice"))).json()
    assert detail["messages"] == [] and detail["draft"] == "change things"
    assert await listing(web, pid) == ["plan.md"]
    assert await plan_text(web, pid) == PLAN
