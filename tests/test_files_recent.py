"""M19: the files whose content changed most recently, for the drilled
sidebar's Recent files section."""

import httpx
from conftest import as_user, set_project_mode
from fastapi import FastAPI
from test_files_routes import mkdir, upload
from test_files_seen import seen, uploaded
from test_files_upload import execute, new_project, put_file
from test_revert import revert, setup, tool_write


def recent_url(project_id: str, limit: int | None = None) -> str:
    query = "" if limit is None else f"?limit={limit}"
    return f"/api/projects/{project_id}/files/recent{query}"


async def recent(
    client: httpx.AsyncClient, project_id: str, uid: str = "alice", **kwargs: int
) -> list[dict]:
    response = await client.get(recent_url(project_id, kwargs.get("limit")), headers=as_user(uid))
    assert response.status_code == 200, response.text
    return response.json()["files"]


async def test_newest_content_first_with_parent_path(client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    docs = (await mkdir(client, project_id, "docs")).json()
    inner = (await mkdir(client, project_id, "inner", parent=docs["id"])).json()
    await upload(client, project_id, b"a", "a.txt")
    await upload(client, project_id, b"b", "b.md", folder_id=inner["id"])
    await upload(client, project_id, b"c", "c.txt", folder_id=docs["id"])
    files = await recent(client, project_id)
    assert [(f["name"], f["path"]) for f in files] == [
        ("c.txt", "docs"),
        ("b.md", "docs/inner"),
        ("a.txt", ""),
    ]
    assert all(f["kind"] == "file" and f["latest"]["reader"] == "text" for f in files)
    assert files[0]["changed_unseen"] is False


async def test_a_new_version_moves_a_file_up_and_a_rename_does_not(
    client: httpx.AsyncClient,
) -> None:
    project_id = await new_project(client)
    a = await upload(client, project_id, b"a", "a.txt")
    await upload(client, project_id, b"b", "b.txt")
    renamed = await client.put(
        f"/api/projects/{project_id}/entries/{a['id']}",
        json={"name": "z.txt"},
        headers=as_user("alice"),
    )
    assert renamed.status_code == 200, renamed.text
    assert [f["name"] for f in await recent(client, project_id)] == ["b.txt", "z.txt"]
    replaced = await put_file(client, project_id, b"a2", "z.txt", on_conflict="replace")
    assert replaced.status_code in (200, 201), replaced.text
    assert [f["name"] for f in await recent(client, project_id)] == ["z.txt", "b.txt"]


async def test_a_hidden_newest_version_falls_back(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    a = await upload(client, project_id, b"a", "a.txt")
    await upload(client, project_id, b"b", "b.txt")
    replaced = (await put_file(client, project_id, b"a2", "a.txt", on_conflict="replace")).json()[
        "entry"
    ]
    await execute(
        app,
        "UPDATE project_file_versions SET hidden_at = 't' WHERE id = ?",
        replaced["latest"]["id"],
    )
    assert [f["name"] for f in await recent(client, project_id)] == ["b.txt", "a.txt"]
    await execute(
        app, "UPDATE project_file_versions SET hidden_at = 't' WHERE entry_id = ?", a["id"]
    )
    assert [f["name"] for f in await recent(client, project_id)] == ["b.txt"]


async def test_limit_bounds_and_default(client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    for n in range(8):
        await upload(client, project_id, str(n).encode(), f"f{n}.txt")
    assert len(await recent(client, project_id)) == 6
    assert [f["name"] for f in await recent(client, project_id, limit=2)] == ["f7.txt", "f6.txt"]
    for bad in (0, 21):
        response = await client.get(recent_url(project_id, bad), headers=as_user("alice"))
        assert response.status_code == 422


async def test_empty_project_and_folders_only(client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    assert await recent(client, project_id) == []
    await mkdir(client, project_id, "docs")
    assert await recent(client, project_id) == []


async def test_owner_only(client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    await upload(client, project_id, b"a", "a.txt")
    response = await client.get(recent_url(project_id), headers=as_user("bob"))
    assert response.status_code == 404
    missing = await client.get(recent_url("0" * 32), headers=as_user("alice"))
    assert missing.status_code == 404


async def test_project_mode_off(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    await set_project_mode(app, False)
    response = await client.get(recent_url(project_id), headers=as_user("alice"))
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "project_mode_off"


async def test_an_undone_write_floats_the_file_up_without_a_mark(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Undo and Stop put a file back with a new (``reverted``) version: the
    file moves to the top, and the copy marks nothing."""
    project_id, chat_id = await setup(app, client)
    notes = await uploaded(client, project_id, "notes.md", b"v1\n")
    await uploaded(client, project_id, "other.md", b"o1\n")
    await seen(client, project_id)
    await tool_write(app, project_id, chat_id, "t1", "v2\n", entry_id=notes)
    first = await recent(client, project_id)
    assert [(f["name"], f["changed_unseen"]) for f in first] == [
        ("notes.md", True),
        ("other.md", False),
    ]
    await uploaded(client, project_id, "newer.md", b"n1\n")
    assert (await recent(client, project_id))[0]["name"] == "newer.md"
    await revert(app, chat_id, "t1")
    after = await recent(client, project_id)
    assert (after[0]["name"], after[0]["changed_unseen"]) == ("notes.md", False)
    assert after[0]["latest"]["action"] == "reverted"


async def test_recent_is_never_read_as_a_file_id(client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    response = await client.get(recent_url(project_id), headers=as_user("alice"))
    assert response.status_code == 200
    assert response.json() == {"files": []}


async def test_the_exact_keys_of_a_row(client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    await upload(client, project_id, b"a", "a.txt")
    (row,) = await recent(client, project_id)
    assert set(row) == {
        "id",
        "kind",
        "name",
        "parent_id",
        "created_at",
        "updated_at",
        "changed_unseen",
        "size",
        "version_count",
        "latest",
        "path",
    }
