"""Deleting project files, folders and versions around attachments: a row
not sent yet (a composer's chip, pages and all) goes with what it
references, so the confirms' figures are exact and only chats keep
versions; one version's History row says how many chats keep it; a sent
row still hides or detaches as before; a send racing the delete ends as
``attachment_unavailable``."""

from typing import Any

import httpx
from conftest import as_user
from fastapi import FastAPI
from pdf_fixtures import simple_pdf
from test_attachment_send import send
from test_files_upload import new_project, query
from test_project_attach import JSON, VISION, attach, chat, folder, seed, upload

from bungalow import turnrun

ALICE = as_user("alice") | JSON


async def staged(client: httpx.AsyncClient, project_id: str, entry: dict[str, Any]) -> str:
    response = await attach(client, project_id, entry, VISION)
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def sent(
    client: httpx.AsyncClient, project_id: str, entry: dict[str, Any], version_id: str | None = None
) -> str:
    conversation_id = await chat(client, project_id)
    response = await attach(
        client, project_id, entry, {"conversation_id": conversation_id}, version_id=version_id
    )
    assert response.status_code == 201, response.text
    result = await send(client, conversation_id, "x", [response.json()["id"]])
    assert result.status_code == 201, result.text
    return conversation_id


async def get_json(client: httpx.AsyncClient, url: str) -> Any:
    response = await client.get(url, headers=as_user("alice"))
    assert response.status_code == 200, response.text
    return response.json()


async def attachment_count(app: FastAPI) -> int:
    return (await query(app, "SELECT COUNT(*) FROM attachments"))[0][0]


async def test_a_file_delete_takes_its_unsent_rows_and_frees_what_it_said(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    data = simple_pdf(2)
    entry = await upload(client, project_id, data, "d.pdf")
    await staged(client, project_id, entry)
    assert await attachment_count(app) == 3  # the document and its pages
    summary = await get_json(
        client, f"/api/projects/{project_id}/entries/{entry['id']}/delete-summary"
    )
    assert (summary["bytes_freed"], summary["chats_keeping"]) == (len(data), 0)
    response = await client.delete(
        f"/api/projects/{project_id}/entries/{entry['id']}", headers=ALICE
    )
    assert response.status_code == 204
    assert await attachment_count(app) == 0
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions") == [(0,)]
    assert await query(app, "SELECT COUNT(*) FROM file_blobs") == [(0,)]


async def test_a_folder_and_several_entries_take_their_unsent_rows(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    box = await folder(client, project_id, "box")
    inner = await folder(client, project_id, "inner", box)
    deep = await upload(client, project_id, b"deep words", "d.txt", folder_id=inner)
    loose = await upload(client, project_id, b"loose words", "l.txt")
    kept = await upload(client, project_id, b"kept words", "k.txt")
    for entry in (deep, loose, kept):
        await staged(client, project_id, entry)
    summary = await client.post(
        f"/api/projects/{project_id}/entries/delete-summary",
        json={"ids": [box, loose["id"]]},
        headers=ALICE,
    )
    assert summary.json()["bytes_freed"] == len(b"deep words") + len(b"loose words")
    response = await client.post(
        f"/api/projects/{project_id}/entries/delete",
        json={"ids": [box, loose["id"]]},
        headers=ALICE,
    )
    assert response.status_code == 200, response.text
    assert await query(app, "SELECT version_id FROM attachments") == [(kept["latest"]["id"],)]
    assert await query(app, "SELECT size FROM file_blobs") == [(len(b"kept words"),)]


async def test_a_sent_row_still_detaches_and_says_so(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"sent words", "s.txt")
    await sent(client, project_id, entry)
    await staged(client, project_id, entry)
    summary = await get_json(
        client, f"/api/projects/{project_id}/entries/{entry['id']}/delete-summary"
    )
    assert (summary["bytes_freed"], summary["chats_keeping"]) == (0, 1)
    await client.delete(f"/api/projects/{project_id}/entries/{entry['id']}", headers=ALICE)
    assert await query(app, "SELECT entry_id FROM project_file_versions") == [(None,)]
    assert await query(app, "SELECT message_id IS NOT NULL FROM attachments") == [(1,)]


async def test_one_versions_delete_takes_its_unsent_rows_and_history_counts_chats(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    first = await upload(client, project_id, b"one!", "v.txt")
    await upload(client, project_id, b"two!!", "v.txt", on_conflict="replace")
    await upload(client, project_id, b"three", "v.txt", on_conflict="replace")
    v1 = first["latest"]["id"]
    history_url = f"/api/projects/{project_id}/files/{first['id']}/versions"
    staged_rows = []
    for version_id in (v1, v1):
        response = await attach(client, project_id, first, VISION, version_id=version_id)
        staged_rows.append(response.json()["id"])
    versions = (await get_json(client, history_url))["versions"]
    v2 = versions[1]["id"]
    await sent(client, project_id, first, version_id=v2)
    await sent(client, project_id, first, version_id=v2)
    versions = (await get_json(client, history_url))["versions"]
    assert [(v["number"], v["frees_bytes"], v["chats_keeping"]) for v in versions] == [
        (3, 0, 0),
        (2, 0, 2),
        (1, 4, 0),
    ]
    response = await client.delete(f"{history_url}/{v1}", headers=ALICE)
    assert response.status_code == 204
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions WHERE id = ?", v1) == [(0,)]
    assert await query(app, "SELECT COUNT(*) FROM attachments WHERE message_id IS NULL") == [(0,)]
    response = await client.delete(f"{history_url}/{v2}", headers=ALICE)
    assert response.status_code == 204
    hidden = await query(
        app, "SELECT hidden_at IS NOT NULL FROM project_file_versions WHERE id = ?", v2
    )
    assert hidden == [(1,)]


async def test_a_pdf_sent_once_is_one_chat_keeping_it_whatever_its_pages(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """A sent PDF links its document and every page to the version: the
    counts are chats, not rows."""
    await seed(app)
    project_id = await new_project(client)
    first = await upload(client, project_id, simple_pdf(3), "d.pdf")
    await sent(client, project_id, first)
    latest = await upload(client, project_id, simple_pdf(4), "d.pdf", on_conflict="replace")
    url = f"/api/projects/{project_id}/files/{first['id']}/versions"
    versions = (await get_json(client, url))["versions"]
    assert [v["chats_keeping"] for v in versions] == [0, 1]
    entry = await get_json(
        client, f"/api/projects/{project_id}/entries/{first['id']}/delete-summary"
    )
    older = await get_json(client, f"{url}/delete-summary?older_than={latest['latest']['id']}")
    assert (entry["chats_keeping"], older["chats_keeping"]) == (1, 1)


async def test_deleting_older_versions_takes_their_unsent_rows(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    first = await upload(client, project_id, b"older bytes", "v.txt")
    latest = await upload(client, project_id, b"newest", "v.txt", on_conflict="replace")
    v1 = first["latest"]["id"]
    await attach(client, project_id, first, VISION, version_id=v1)
    current = latest["latest"]["id"]
    await attach(client, project_id, latest, VISION, version_id=current)
    url = f"/api/projects/{project_id}/files/{first['id']}/versions"
    summary = await get_json(client, f"{url}/delete-summary?older_than={current}")
    assert (summary["bytes_freed"], summary["chats_keeping"]) == (len(b"older bytes"), 0)
    response = await client.delete(f"{url}?older_than={current}", headers=ALICE)
    assert (response.status_code, response.json()) == (200, {"removed": 1})
    assert await query(app, "SELECT version_id FROM attachments") == [(current,)]
    assert await query(app, "SELECT size FROM file_blobs") == [(len(b"newest"),)]


async def test_a_send_racing_a_file_delete_is_attachment_unavailable(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: Any
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"racing words", "r.txt")
    conversation_id = await chat(client, project_id)
    response = await attach(client, project_id, entry, {"conversation_id": conversation_id})
    row_id = response.json()["id"]
    real = turnrun.check_availability

    async def delete_first(*args: Any, **kwargs: Any) -> Any:
        deleted = await client.delete(
            f"/api/projects/{project_id}/entries/{entry['id']}", headers=ALICE
        )
        assert deleted.status_code == 204
        return await real(*args, **kwargs)

    monkeypatch.setattr(turnrun, "check_availability", delete_first)
    response = await send(client, conversation_id, "read", [row_id], stream=True)
    events = [line for line in response.text.splitlines() if line.startswith("data: ")]
    assert '"error": "attachment_unavailable"' in events[-1]
    assert await attachment_count(app) == 0
