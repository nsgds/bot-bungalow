"""What counts as interaction — the two stamps the admin's cleanups read,
``conversations.updated_at`` and ``projects.updated_at`` — counted by a
trigger on every write of either: a reply landing and a rename stamp a chat;
Undo, a compaction, a failed or a stopped send, a draft save, the detail,
availability and reattach don't. Deleting a project chat stamps its project
(so its last activity never moves backwards); deleting a Simple chat stamps
nothing. Every file change stamps its project, moves and bulk deletes
included; reading, previewing and downloading don't."""

import asyncio
from typing import Any

import httpx
from conftest import as_user, png_bytes, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from pdf_fixtures import simple_pdf
from test_attachments import wait_until
from test_disk import new_chat
from test_files_upload import execute, new_project, put_file, query
from test_streaming_routes import sse_events

from bungalow.streamhub import hub

JSON = {"Content-Type": "application/json"}
ALICE = as_user("alice")


async def count_stamps(app: FastAPI) -> None:
    await execute(app, "CREATE TABLE stamps (kind TEXT, id TEXT)")
    for table, kind in (("conversations", "chat"), ("projects", "project")):
        await execute(
            app,
            f"CREATE TRIGGER {kind}_stamps AFTER UPDATE OF updated_at ON {table}"
            f" BEGIN INSERT INTO stamps VALUES ('{kind}', NEW.id); END",
        )


async def stamps(app: FastAPI) -> list[tuple[str, str]]:
    """The stamps written since the last call."""
    rows = await query(app, "SELECT kind, id FROM stamps ORDER BY rowid")
    await execute(app, "DELETE FROM stamps")
    return rows


async def send(client: httpx.AsyncClient, chat: str, content: str, **fields: Any) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{chat}/messages", json={"content": content, **fields}, headers=ALICE
    )


async def test_a_reply_and_a_rename_stamp_a_chat_and_nothing_else_does(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    chat = await new_chat(client)
    await count_stamps(app)
    url = f"/api/conversations/{chat}"

    assert (await send(client, chat, "q1")).status_code == 201
    assert await stamps(app) == [("chat", chat)]
    assert (await client.put(url, json={"title": "Renamed"}, headers=ALICE)).status_code == 200
    assert await stamps(app) == [("chat", chat)]

    draft = {"draft": "half a thought", "composer_prefs": {"streaming": True}}
    assert (await client.put(f"{url}/draft", json=draft, headers=ALICE)).status_code == 200
    for path in ("", "/meta", "/availability"):
        assert (await client.get(f"{url}{path}", headers=ALICE)).status_code == 200, path
    assert (await client.get(f"{url}/stream", headers=ALICE)).status_code == 404
    assert (await client.post(f"{url}/undo", json={}, headers=ALICE)).status_code == 200
    assert await stamps(app) == []

    fake_openai.fail_status = 503
    assert (await send(client, chat, "doomed")).status_code == 502
    fake_openai.fail_status = None
    assert await stamps(app) == []

    release = asyncio.Event()
    fake_openai.script_stream(["Hel", release, "lo"])
    sending = asyncio.create_task(send(client, chat, "stopped", stream=True))
    await wait_until(lambda: (g := hub.get(chat)) is not None and len(g.events) >= 1)
    reattached = asyncio.create_task(client.get(f"{url}/stream", headers=ALICE))
    await asyncio.sleep(0.05)
    assert (await client.post(f"{url}/cancel", json={}, headers=ALICE)).status_code == 200
    release.set()
    assert sse_events((await sending).text)[-1]["type"] == "cancelled"
    assert sse_events((await reattached).text)[-1]["type"] == "cancelled"
    assert await stamps(app) == []

    for n in (2, 3, 4):
        assert (await send(client, chat, f"q{n}")).status_code == 201
    assert await stamps(app) == [("chat", chat)] * 3
    fake_openai.script("A summary of the start.")
    assert (await client.post(f"{url}/compact", headers=ALICE | JSON)).status_code == 202
    await wait_until(lambda: not hub.busy(chat))
    summary = await query(app, "SELECT summary FROM conversations WHERE id = ?", chat)
    assert summary == [("A summary of the start.",)]
    assert await stamps(app) == []


async def test_deleting_a_project_chat_stamps_its_project(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project = await new_project(client)
    await new_chat(client, project)
    newest = await new_chat(client, project)
    other = await new_project(client, name="Other")
    simple = await new_chat(client)

    async def listed() -> list[dict[str, Any]]:
        return (await client.get("/api/projects", headers=ALICE)).json()

    before = next(p["last_active"] for p in await listed() if p["id"] == project)
    assert (await listed())[0]["id"] == other
    await count_stamps(app)
    response = await client.delete(f"/api/conversations/{newest}", headers=ALICE | JSON)
    assert response.status_code == 204
    assert await stamps(app) == [("project", project)]
    # Its newest chat went, yet its last activity moved forward, to the top.
    after = await listed()
    assert after[0]["id"] == project and after[0]["last_active"] > before
    response = await client.delete(f"/api/conversations/{simple}", headers=ALICE | JSON)
    assert response.status_code == 204
    assert await stamps(app) == []


async def test_every_file_change_stamps_its_project_and_reading_does_not(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project = await new_project(client)
    base = f"/api/projects/{project}"

    async def put(data: bytes, name: str, **kwargs: Any) -> dict[str, Any]:
        response = await put_file(client, project, data, name, **kwargs)
        assert response.status_code in (200, 201), response.text
        return response.json()["entry"]

    folder = (await client.post(f"{base}/folders", json={"name": "docs"}, headers=ALICE)).json()
    text = await put(b"one", "a.txt")
    first = text["latest"]["id"]
    second = (await put(b"two", "a.txt", on_conflict="replace"))["latest"]["id"]
    third = (await put(b"three", "a.txt", on_conflict="replace"))["latest"]["id"]
    image = await put(png_bytes((8, 8)), "pic.png")
    pdf = await put(simple_pdf(1), "d.pdf")
    spare = [await put(f"spare {n}".encode(), f"s{n}.txt") for n in (1, 2, 3)]
    versions = f"{base}/files/{text['id']}/versions"
    await count_stamps(app)

    changes: list[tuple[str, str, str, Any]] = [
        ("new folder", "POST", f"{base}/folders", {"name": "more"}),
        ("rename", "PUT", f"{base}/entries/{spare[0]['id']}", {"name": "renamed.txt"}),
        ("move", "POST", f"{base}/entries/move", {"ids": [spare[0]["id"]], "to": folder["id"]}),
        ("restore", "POST", f"{versions}/{first}/restore", {}),
        ("delete a version", "DELETE", f"{versions}/{second}", None),
        ("delete older versions", "DELETE", f"{versions}?older_than={third}", None),
        ("delete several", "POST", f"{base}/entries/delete", {"ids": [spare[1]["id"]]}),
        ("delete one", "DELETE", f"{base}/entries/{spare[2]['id']}", None),
    ]
    assert await stamps(app) == []
    for label, data, kwargs in (
        ("upload", b"new", {}),
        ("replace", b"newer", {"on_conflict": "replace"}),
        ("keep both", b"newest", {"on_conflict": "keep_both"}),
    ):
        await put(data, "new.txt", **kwargs)
        assert await stamps(app) == [("project", project)], label
    for label, method, path, body in changes:
        response = await client.request(method, path, json=body, headers=ALICE | JSON)
        assert response.is_success, (label, response.text)
        assert await stamps(app) == [("project", project)], label

    image_url = f"{base}/files/{image['id']}/versions/{image['latest']['id']}"
    pdf_url = f"{base}/files/{pdf['id']}/versions/{pdf['latest']['id']}"
    latest = (await client.get(f"{base}/files/{text['id']}", headers=ALICE)).json()
    text_url = f"{versions}/{latest['entry']['latest']['id']}"
    reads = [
        ("GET", f"{text_url}/text", None),
        ("GET", f"{text_url}/download", None),
        ("GET", f"{image_url}/image", None),
        ("GET", f"{pdf_url}/pages", None),
        ("GET", f"{pdf_url}/pages/1", None),
        ("GET", versions, None),
        ("GET", f"{base}/files/{text['id']}", None),
        ("GET", f"{base}/folders/root", None),
        ("GET", f"{base}/folders", None),
        ("GET", "/api/storage", None),
        ("GET", base, None),
        ("GET", f"{base}/delete-summary", None),
        ("POST", f"{base}/files/check", {"files": [{"dir": "", "name": "x.txt"}]}),
        ("POST", f"{base}/entries/delete-summary", {"ids": [folder["id"]]}),
    ]
    for method, path, body in reads:
        response = await client.request(method, path, json=body, headers=ALICE | JSON)
        assert response.is_success, (path, response.text)
    # Replacing a file with the bytes it already has changes nothing either.
    unchanged = await put_file(client, project, b"newer", "new.txt", on_conflict="replace")
    assert unchanged.json()["outcome"] == "unchanged"
    assert await stamps(app) == []
