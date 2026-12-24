"""M9.2a: the project file store past the upload — folders and their
listing, the dry-run check a drop is planned with, the file lookup, rename,
entry delete and its summary (one entry, or many at once: M9.4), versions
(History, restore, delete one or all older ones, the hide-instead rule),
download, and the text, image and PDF previews with their cache and render
tasks — plus the PDF worker's ``first`` mode. Moves: test_files_move.py."""

import asyncio
import contextlib
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import as_user, jpeg_bytes, make_settings, png_bytes, seed_model, set_project_mode
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from pdf_fixtures import encrypted_pdf, simple_pdf
from test_attachments import insert_byteless, insert_message, version_exists, wait_until
from test_files_upload import (
    MIB,
    add_folder,
    blob_files,
    disk,
    execute,
    new_project,
    put_file,
    put_limits,
    query,
)

from bungalow import filestore, pdf
from bungalow.main import create_app

JSON = {"Content-Type": "application/json"}


async def mkdir(
    client: httpx.AsyncClient,
    project_id: str,
    name: str,
    parent: str | None = None,
    on_conflict: str | None = None,
    uid: str = "alice",
) -> httpx.Response:
    body: dict[str, Any] = {"parent_id": parent, "name": name}
    if on_conflict is not None:
        body["on_conflict"] = on_conflict
    return await client.post(
        f"/api/projects/{project_id}/folders", json=body, headers=as_user(uid)
    )


async def upload(
    client: httpx.AsyncClient, project_id: str, data: bytes, name: str, **kwargs: Any
) -> dict[str, Any]:
    response = await put_file(client, project_id, data, name, **kwargs)
    assert response.status_code in (200, 201), response.text
    return response.json()["entry"]


async def get(client: httpx.AsyncClient, path: str, uid: str = "alice") -> httpx.Response:
    return await client.get(path, headers=as_user(uid))


async def delete(client: httpx.AsyncClient, path: str, uid: str = "alice") -> httpx.Response:
    return await client.delete(path, headers=as_user(uid) | JSON)


async def updated_at(app: FastAPI, project_id: str) -> str:
    return (await query(app, "SELECT updated_at FROM projects WHERE id = ?", project_id))[0][0]


def version_url(project_id: str, file_id: str, version_id: str) -> str:
    return f"/api/projects/{project_id}/files/{file_id}/versions/{version_id}"


def latest_url(project_id: str, entry: dict[str, Any], route: str) -> str:
    """A route of the entry's latest version."""
    return f"{version_url(project_id, entry['id'], entry['latest']['id'])}/{route}"


async def versions_of(app: FastAPI, entry_id: str) -> list[tuple[Any, ...]]:
    return await query(
        app,
        "SELECT id, number, blob_id, hidden_at FROM project_file_versions WHERE entry_id = ?"
        " ORDER BY number",
        entry_id,
    )


def raw_json(body: str) -> dict[str, Any]:
    return {"content": body.encode(), "headers": as_user("alice") | JSON}


# --- folders and the listing ---------------------------------------------------


async def test_folders_and_their_listing(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    before = await updated_at(app, project_id)
    created = await mkdir(client, project_id, "docs")
    assert created.status_code == 201, created.text
    docs = created.json()
    assert {k: docs[k] for k in ("kind", "name", "parent_id", "child_count")} == {
        "kind": "folder",
        "name": "docs",
        "parent_id": None,
        "child_count": 0,
    }
    assert await updated_at(app, project_id) > before
    sub = (await mkdir(client, project_id, "Sub", parent=docs["id"])).json()
    assert sub["parent_id"] == docs["id"]
    await upload(client, project_id, b"x", "b.txt")
    await upload(client, project_id, b"y", "A.txt")
    await mkdir(client, project_id, "zeta")
    await upload(client, project_id, b"z", "inner.md", folder_id=docs["id"])

    root = (await get(client, f"/api/projects/{project_id}/folders/root")).json()
    assert root["folder"] == {"id": None, "name": None, "path": []}
    assert root["project_entries"] == 6
    # Folders first, then files, each by name key (case folded).
    assert [(e["kind"], e["name"]) for e in root["entries"]] == [
        ("folder", "docs"),
        ("folder", "zeta"),
        ("file", "A.txt"),
        ("file", "b.txt"),
    ]
    assert root["entries"][0]["child_count"] == 2
    assert root["entries"][2]["latest"]["reader"] == "text"
    inside = (await get(client, f"/api/projects/{project_id}/folders/{sub['id']}")).json()
    assert inside["folder"] == {
        "id": sub["id"],
        "name": "Sub",
        "path": [{"id": docs["id"], "name": "docs"}],
    }
    assert inside["entries"] == []
    file_id = root["entries"][2]["id"]
    for missing in (filestore.new_id(), file_id, "not-an-id"):
        response = await get(client, f"/api/projects/{project_id}/folders/{missing}")
        assert (response.status_code, response.json()["detail"]) == (404, "folder not found")
    response = await get(client, f"/api/projects/{filestore.new_id()}/folders/root")
    assert (response.status_code, response.json()["detail"]) == (404, "project not found")


async def test_every_folder_of_a_project_by_name_key(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """``GET …/folders``: the whole tree's folders flat, files never, in
    name-key order — so each folder's children come in the order its
    listing shows them."""
    project_id = await new_project(client)
    folders_url = f"/api/projects/{project_id}/folders"
    assert (await get(client, folders_url)).json() == {"folders": []}
    await upload(client, project_id, b"x", "aaa.txt")
    assert (await get(client, folders_url)).json() == {"folders": []}

    docs = (await mkdir(client, project_id, "docs")).json()["id"]
    zeta = (await mkdir(client, project_id, "Zeta")).json()["id"]
    alpha = (await mkdir(client, project_id, "alpha")).json()["id"]
    sub = (await mkdir(client, project_id, "Sub", parent=docs)).json()["id"]
    api = (await mkdir(client, project_id, "api", parent=docs)).json()["id"]
    deep = (await mkdir(client, project_id, "x", parent=sub)).json()["id"]
    notes = [
        (await mkdir(client, project_id, "notes", parent=parent)).json()["id"]
        for parent in (None, zeta)
    ]
    await upload(client, project_id, b"y", "0.txt", folder_id=docs)
    await upload(client, project_id, b"z", "b.txt", folder_id=deep)

    response = await get(client, folders_url)
    assert response.status_code == 200
    folders = response.json()["folders"]
    assert all(set(f) == {"id", "name", "parent_id", "changed_unseen"} for f in folders)
    names = ["alpha", "api", "docs", "notes", "notes", "Sub", "x", "Zeta"]
    assert [f["name"] for f in folders] == names
    assert {f["id"]: f["parent_id"] for f in folders} == {
        alpha: None,
        api: docs,
        docs: None,
        notes[0]: None,
        notes[1]: zeta,
        sub: docs,
        deep: sub,
        zeta: None,
    }
    # One key under two parents: by id.
    assert [f["id"] for f in folders if f["name"] == "notes"] == sorted(notes)
    for parent in (None, docs, sub, zeta, alpha, api, deep):
        listing = (await get(client, f"{folders_url}/{parent or 'root'}")).json()
        shown = [e["id"] for e in listing["entries"] if e["kind"] == "folder"]
        assert [f["id"] for f in folders if f["parent_id"] == parent] == shown, parent

    renamed = await client.put(
        f"/api/projects/{project_id}/entries/{zeta}",
        json={"name": "beta"},
        headers=as_user("alice") | JSON,
    )
    assert renamed.status_code == 200, renamed.text
    folders = (await get(client, folders_url)).json()["folders"]
    assert [f["name"] for f in folders if f["parent_id"] is None] == [
        "alpha",
        "beta",
        "docs",
        "notes",
    ]
    moved = await client.post(
        f"/api/projects/{project_id}/entries/move",
        json={"ids": [deep], "to": alpha},
        headers=as_user("alice") | JSON,
    )
    assert moved.status_code == 200, moved.text
    folders = (await get(client, folders_url)).json()["folders"]
    assert {f["id"]: f["parent_id"] for f in folders}[deep] == alpha

    for missing in (filestore.new_id(), "root"):
        response = await get(client, f"/api/projects/{missing}/folders")
        assert (response.status_code, response.json()["detail"]) == (404, "project not found")
    response = await get(client, folders_url, uid="bob")
    assert (response.status_code, response.json()["detail"]) == (404, "project not found")


async def test_folder_names_conflicts_and_depth(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    docs = (await mkdir(client, project_id, "docs")).json()
    asked = await mkdir(client, project_id, "DOCS")
    assert asked.status_code == 409
    assert asked.json()["detail"]["error"] == "name_conflict"
    assert asked.json()["detail"]["existing"]["id"] == docs["id"]
    merged = await mkdir(client, project_id, "Docs ", on_conflict="merge")
    assert (merged.status_code, merged.json()) == (200, docs)
    kept = await mkdir(client, project_id, "docs", on_conflict="keep_both")
    assert (kept.status_code, kept.json()["name"]) == (201, "docs (2)")
    kept = await mkdir(client, project_id, "docs", on_conflict="keep_both")
    assert kept.json()["name"] == "docs (3)"
    await upload(client, project_id, b"x", "notes.md")
    onto_file = await mkdir(client, project_id, "notes.md", on_conflict="merge")
    assert onto_file.status_code == 409
    assert onto_file.json()["detail"]["error"] == "kind_conflict"
    assert onto_file.json()["detail"]["existing"]["kind"] == "file"
    assert (await mkdir(client, project_id, "notes.md")).json()["detail"]["error"] == (
        "name_conflict"
    )
    # A folder never splits at a dot.
    kept = await mkdir(client, project_id, "notes.md", on_conflict="keep_both")
    assert kept.json()["name"] == "notes.md (2)"
    for name, reason in (("a/b", "slash"), ("  ", "empty"), ("..", "dot")):
        refused = await mkdir(client, project_id, name)
        assert refused.status_code == 422
        assert refused.json()["detail"]["reason"] == reason
    for body in ('{"name": "a\\ud800"}', '{"parent_id": "\\ud800", "name": "x"}'):
        surrogate = await client.post(f"/api/projects/{project_id}/folders", **raw_json(body))
        assert surrogate.status_code == 422  # the app-wide guard's
        assert surrogate.json()["detail"]["error"] == "bad_character"
    listing = (await get(client, f"/api/projects/{project_id}/folders/root")).json()
    file_id = listing["entries"][-1]["id"]
    for parent in (f'"{filestore.new_id()}"', f'"{file_id}"', '"docs"'):
        response = await client.post(
            f"/api/projects/{project_id}/folders",
            **raw_json(f'{{"parent_id": {parent}, "name": "x"}}'),
        )
        assert (response.status_code, response.json()["detail"]) == (404, "folder not found")
    parent = None
    for level in range(filestore.DEPTH_MAX):
        made = await mkdir(client, project_id, f"level {level}", parent=parent)
        assert made.status_code == 201, (level, made.text)
        parent = made.json()["id"]
    too_deep = await mkdir(client, project_id, "one more", parent=parent)
    assert too_deep.status_code == 422
    assert too_deep.json()["detail"] == {
        "error": "too_deep",
        "message": too_deep.json()["detail"]["message"],
        "max": filestore.DEPTH_MAX,
    }
    # A file inside the deepest folder is fine: only folders count.
    leaf = await put_file(client, project_id, b"x", "leaf.txt", folder_id=parent)
    assert leaf.status_code == 201


async def test_an_invisible_character_makes_no_twin_and_no_blank_name(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    await upload(client, project_id, b"x", "report.pdf")
    twin = await put_file(client, project_id, b"y", "report\u034f.pdf")
    assert (twin.status_code, twin.json()["detail"]["error"]) == (409, "name_conflict")
    assert (await mkdir(client, project_id, "docs")).status_code == 201
    folder_twin = await mkdir(client, project_id, "d\u034focs")
    assert (folder_twin.status_code, folder_twin.json()["detail"]["error"]) == (
        409,
        "name_conflict",
    )
    for blank in ("\u034f", "\u2800", "\u0301"):
        refused = await mkdir(client, project_id, blank)
        assert refused.status_code == 422, repr(blank)
        assert refused.json()["detail"]["reason"] == "invisible"
    assert (await mkdir(client, project_id, "\u00af")).status_code == 201  # a spacing macron
    assert (await put_file(client, project_id, b"z", "\u203e")).status_code == 201
    listing = (await get(client, f"/api/projects/{project_id}/folders/root")).json()
    assert [e["name"] for e in listing["entries"]] == ["\u00af", "docs", "\u203e", "report.pdf"]


async def test_folder_caps(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    monkeypatch.setattr(filestore, "ENTRIES_PER_PROJECT_MAX", 2)
    await mkdir(client, project_id, "a")
    await mkdir(client, project_id, "b")
    refused = await mkdir(client, project_id, "c")
    assert refused.status_code == 422
    assert refused.json()["detail"]["error"] == "too_many_entries"
    assert refused.json()["detail"]["scope"] == "project"
    monkeypatch.setattr(filestore, "ENTRIES_PER_PROJECT_MAX", 100)
    monkeypatch.setattr(filestore, "ENTRIES_PER_PERSON_MAX", 2)
    other = await new_project(client, name="Other")
    refused = await mkdir(client, other, "c")
    assert refused.json()["detail"]["scope"] == "person"


# --- the dry-run check ------------------------------------------------------------


async def check(
    client: httpx.AsyncClient,
    project_id: str,
    dirs: list[str],
    files: list[tuple[str, str]],
    folder_id: str | None = None,
    uid: str = "alice",
) -> httpx.Response:
    return await client.post(
        f"/api/projects/{project_id}/files/check",
        json={
            "folder_id": folder_id,
            "dirs": dirs,
            "files": [{"dir": d, "name": n} for d, n in files],
        },
        headers=as_user(uid),
    )


async def test_check_plans_a_drop_by_index(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    docs = (await mkdir(client, project_id, "docs")).json()
    cafe = (await mkdir(client, project_id, "Café")).json()
    await upload(client, project_id, b"x", "notes.md")
    await upload(client, project_id, b"y", "readme.txt", folder_id=docs["id"])
    clash = await upload(client, project_id, b"f", "clash")
    before = await query(app, "SELECT COUNT(*) FROM project_entries")
    response = await check(
        client,
        project_id,
        dirs=[
            "docs ",  # a trailing space maps to docs
            "Café",  # decomposed maps to the composed Café
            "new",
            "NEW",  # the same new folder: counted once
            "new/deeper",
            "clash",
            "clash/under",
            "bad/",
            "docs/sub",
        ],
        files=[
            ("", "notes.md"),
            ("", "fresh.txt"),
            ("docs ", "README.TXT"),
            ("new", "a.txt"),
            ("clash", "b.txt"),
            ("", "a/b"),
            ("Café", "x"),
        ],
    )
    assert response.status_code == 200, response.text
    plan = response.json()
    assert [d["state"] for d in plan["dirs"]] == [
        "exists",
        "exists",
        "new",
        "new",
        "new",
        "conflict",
        "blocked",
        "invalid",
        "new",
    ]
    assert plan["dirs"][0]["existing"]["id"] == docs["id"]
    assert plan["dirs"][1]["existing"]["id"] == cafe["id"]
    assert plan["dirs"][5]["existing"]["id"] == clash["id"]
    assert plan["dirs"][5]["existing"]["kind"] == "file"
    assert plan["dirs"][7]["reason"] == "empty"
    assert "existing" not in plan["dirs"][2] and "existing" not in plan["dirs"][6]
    assert [f["state"] for f in plan["files"]] == [
        "conflict",
        "new",
        "conflict",
        "new",
        "blocked",
        "invalid",
        "new",
    ]
    assert plan["files"][0]["existing"]["name"] == "notes.md"
    assert plan["files"][2]["existing"]["name"] == "readme.txt"
    assert plan["files"][5]["reason"] == "slash"
    # new, new/deeper, docs/sub + fresh.txt, new/a.txt, Café/x.
    assert (plan["new_entries"], plan["project_entries"]) == (6, 5)
    assert await query(app, "SELECT COUNT(*) FROM project_entries") == before


async def test_check_depth_counts_from_the_target_and_the_batch_is_capped(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    parent = None
    for level in range(filestore.DEPTH_MAX - 1):
        parent = await add_folder(app, project_id, f"l{level}", parent=parent)
    response = await check(
        client,
        project_id,
        dirs=["a", "a/b", "a/b/c"],
        files=[("a", "ok.txt"), ("a/b", "no.txt")],
        folder_id=parent,
    )
    plan = response.json()
    assert [d["state"] for d in plan["dirs"]] == ["new", "invalid", "blocked"]
    assert plan["dirs"][1]["reason"] == "too_deep"
    assert [f["state"] for f in plan["files"]] == ["new", "blocked"]
    assert plan["new_entries"] == 2
    top = filestore.BATCH_MAX
    fine = await check(client, project_id, [f"d{i}" for i in range(top - 1)], [("", "f")])
    assert fine.status_code == 200
    over = await check(client, project_id, [f"d{i}" for i in range(top)], [("", "f")])
    assert over.status_code == 422
    assert over.json()["detail"]["error"] == "too_many_items"
    assert over.json()["detail"]["max"] == top
    file_id = (await upload(client, project_id, b"x", "f.txt"))["id"]
    wrong = await check(client, project_id, ["x"], [], folder_id=file_id)
    assert (wrong.status_code, wrong.json()["detail"]) == (404, "folder not found")


# --- the file lookup and rename ----------------------------------------------------


async def test_a_file_comes_with_its_folder_path(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    docs = (await mkdir(client, project_id, "docs")).json()
    sub = (await mkdir(client, project_id, "sub", parent=docs["id"])).json()
    deep = await upload(client, project_id, b"deep", "deep.md", folder_id=sub["id"])
    top = await upload(client, project_id, b"top", "top.md")
    response = (await get(client, f"/api/projects/{project_id}/files/{deep['id']}")).json()
    assert response["entry"] == deep
    assert response["path"] == [
        {"id": docs["id"], "name": "docs"},
        {"id": sub["id"], "name": "sub"},
    ]
    assert (await get(client, f"/api/projects/{project_id}/files/{top['id']}")).json()["path"] == []
    for missing in (docs["id"], filestore.new_id()):
        response = await get(client, f"/api/projects/{project_id}/files/{missing}")
        assert (response.status_code, response.json()["detail"]) == (404, "file not found")


async def test_rename(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    a = await upload(client, project_id, b"a", "a.md")
    b = await upload(client, project_id, b"b", "b.md")
    docs = (await mkdir(client, project_id, "docs")).json()
    url = f"/api/projects/{project_id}/entries"

    async def rename(entry_id: str, name: str) -> httpx.Response:
        return await client.put(f"{url}/{entry_id}", json={"name": name}, headers=as_user("alice"))

    before = await updated_at(app, project_id)
    case_only = await rename(a["id"], "A.MD")
    assert case_only.status_code == 200, case_only.text
    assert (case_only.json()["name"], case_only.json()["id"]) == ("A.MD", a["id"])
    assert await updated_at(app, project_id) > before
    for taken in ("b.md", "B.md "):
        clash = await rename(a["id"], taken)
        assert clash.status_code == 409
        assert clash.json()["detail"]["error"] == "name_conflict"
        assert clash.json()["detail"]["existing"]["id"] == b["id"]
    moved = await rename(docs["id"], "Documents")
    assert (moved.json()["kind"], moved.json()["name"]) == ("folder", "Documents")
    assert (await rename(a["id"], "")).json()["detail"]["reason"] == "empty"
    surrogate = await client.put(f"{url}/{a['id']}", **raw_json('{"name": "x\\udfff"}'))
    assert surrogate.json()["detail"]["error"] == "bad_character"
    missing = await rename(filestore.new_id(), "x")
    assert (missing.status_code, missing.json()["detail"]) == (404, "entry not found")
    # The same name again writes nothing.
    stamp = await updated_at(app, project_id)
    assert (await rename(a["id"], "A.MD")).status_code == 200
    assert await updated_at(app, project_id) == stamp
    listing = (await get(client, f"/api/projects/{project_id}/folders/root")).json()
    assert [e["name"] for e in listing["entries"]] == ["Documents", "A.MD", "b.md"]


# --- entry delete and its summary --------------------------------------------------


async def test_deleting_a_folder_takes_its_subtree_and_frees_unshared_bytes(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    data_dir = app.state.settings.data_dir
    docs = (await mkdir(client, project_id, "docs")).json()
    sub = (await mkdir(client, project_id, "sub", parent=docs["id"])).json()
    first = await upload(client, project_id, b"one", "a.txt", folder_id=docs["id"])
    await upload(client, project_id, b"two!", "a.txt", folder_id=docs["id"], on_conflict="replace")
    await upload(client, project_id, b"shared", "s.txt", folder_id=sub["id"])
    outside = await upload(client, project_id, b"shared", "same.txt")
    solo = await upload(client, project_id, b"solo", "solo.txt")
    summary = await get(client, f"/api/projects/{project_id}/entries/{docs['id']}/delete-summary")
    assert summary.json() == {
        "files": 2,
        "folders": 2,
        "versions": 3,
        "bytes_freed": len(b"one") + len(b"two!"),  # "shared" stays with same.txt
        "chats_keeping": 0,
    }
    file_summary = await get(
        client, f"/api/projects/{project_id}/entries/{first['id']}/delete-summary"
    )
    assert file_summary.json() == {
        "files": 1,
        "folders": 0,
        "versions": 2,
        "bytes_freed": 7,
        "chats_keeping": 0,
    }
    blobs_before = {row[0]: row[1] for row in await query(app, "SELECT id, size FROM file_blobs")}
    db_file = data_dir / "bungalow.db"
    seen: list[tuple[list[str], int]] = []
    real = filestore.unlink_blobs

    def watched(directory: Path, blob_ids: Any) -> int:
        ids = list(blob_ids)
        probe = sqlite3.connect(db_file)
        marks = ",".join("?" * len(ids))
        rows = probe.execute(f"SELECT COUNT(*) FROM file_blobs WHERE id IN ({marks})", ids)
        seen.append((ids, rows.fetchone()[0]))
        probe.close()
        return real(directory, ids)

    monkeypatch.setattr(filestore, "unlink_blobs", watched)
    before = await updated_at(app, project_id)
    response = await delete(client, f"/api/projects/{project_id}/entries/{docs['id']}")
    assert response.status_code == 204
    # Unlinked only after the commit that removed the rows.
    assert len(seen) == 1 and seen[0][1] == 0 and len(seen[0][0]) == 2
    remaining = {row[0] for row in await query(app, "SELECT id FROM project_entries")}
    assert remaining == {outside["id"], solo["id"]}
    assert await query(
        app, "SELECT COUNT(*) FROM project_file_versions WHERE entry_id IS NULL"
    ) == [(0,)]
    after = {row[0] for row in await query(app, "SELECT id FROM file_blobs")}
    assert len(after) == 2 and after < set(blobs_before)
    assert blob_files(app) == after
    assert await updated_at(app, project_id) > before
    again = await delete(client, f"/api/projects/{project_id}/entries/{docs['id']}")
    assert (again.status_code, again.json()["detail"]) == (404, "entry not found")


async def test_a_version_a_chat_keeps_is_detached_then_released_with_the_chat(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project_id = await new_project(client)
    data_dir = app.state.settings.data_dir
    kept = await upload(client, project_id, b"kept bytes", "kept.txt")
    version_id = kept["latest"]["id"]
    message_id = await insert_message(data_dir)
    await insert_byteless(data_dir, version_id, message_id=message_id)
    summary = await get(client, f"/api/projects/{project_id}/entries/{kept['id']}/delete-summary")
    assert summary.json() == {
        "files": 1,
        "folders": 0,
        "versions": 1,
        "bytes_freed": 0,
        "chats_keeping": 1,
    }
    deleted = await delete(client, f"/api/projects/{project_id}/entries/{kept['id']}")
    assert deleted.status_code == 204
    detached = await query(
        app, "SELECT entry_id FROM project_file_versions WHERE id = ?", version_id
    )
    assert detached == [(None,)]
    assert len(blob_files(app)) == 1
    listing = (await get(client, f"/api/projects/{project_id}/folders/root")).json()
    assert listing["entries"] == []
    (conversation_id,) = (
        await query(app, "SELECT conversation_id FROM messages WHERE id = ?", message_id)
    )[0]
    assert (await delete(client, f"/api/conversations/{conversation_id}")).status_code == 204
    assert not await version_exists(data_dir, version_id)
    assert blob_files(app) == set()
    assert await query(app, "SELECT id FROM file_blobs") == []


async def test_deleting_many_counts_the_union_once_and_frees_shared_bytes_once(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app)
    project_id = await new_project(client)
    other = await new_project(client, name="Other")
    data_dir = app.state.settings.data_dir
    docs = (await mkdir(client, project_id, "docs")).json()
    sub = (await mkdir(client, project_id, "sub", parent=docs["id"])).json()
    await upload(client, project_id, b"one", "a.txt", folder_id=docs["id"])
    await upload(client, project_id, b"two!", "a.txt", folder_id=docs["id"], on_conflict="replace")
    await upload(client, project_id, b"shared", "s.txt", folder_id=sub["id"])
    outside = await upload(client, project_id, b"shared", "same.txt")
    solo = await upload(client, project_id, b"solo", "solo.txt")
    pair = [await upload(client, project_id, b"pair", f"pair{n}.txt") for n in (1, 2)]
    kept = await upload(client, project_id, b"kept by a chat", "kept.txt")
    message_id = await insert_message(data_dir)
    await insert_byteless(data_dir, kept["latest"]["id"], message_id=message_id)
    elsewhere = await upload(client, other, b"q", "q.txt")
    bobs = await new_project(client, uid="bob")
    his = await upload(client, bobs, b"b", "b.txt", uid="bob")
    gone = await upload(client, project_id, b"gone", "gone.txt")
    removed = await delete(client, f"/api/projects/{project_id}/entries/{gone['id']}")
    assert removed.status_code == 204
    chosen = [docs["id"], sub["id"], solo["id"], pair[0]["id"], pair[1]["id"], kept["id"]]
    unknown = [gone["id"], his["id"], elsewhere["id"], "delete"]
    url = f"/api/projects/{project_id}/entries"

    async def post(route: str, ids: list[str]) -> httpx.Response:
        return await client.post(f"{url}/{route}", json={"ids": ids}, headers=as_user("alice"))

    summary = await post("delete-summary", [*chosen, docs["id"], *unknown])
    assert summary.json() == {
        "files": 6,  # a.txt, s.txt, solo, the pair, kept
        "folders": 2,
        "versions": 7,
        "bytes_freed": len(b"one") + len(b"two!") + len(b"solo") + len(b"pair"),
        "chats_keeping": 1,
        "gone": 4,
    }
    single = (await get(client, f"{url}/{docs['id']}/delete-summary")).json()
    one = (await post("delete-summary", [docs["id"]])).json()
    assert single == {k: v for k, v in one.items() if k != "gone"} and one["gone"] == 0
    too_many = [filestore.new_id() for _ in range(filestore.ENTRIES_PER_PROJECT_MAX + 1)]
    for route in ("delete-summary", "delete"):
        refused = await post(route, too_many)
        assert (refused.status_code, refused.json()["detail"]["error"]) == (422, "too_many_items")

    # A failure inside the transaction leaves every row.
    rows_before = await query(app, "SELECT * FROM project_entries ORDER BY id")
    stamp = await updated_at(app, project_id)

    async def failing(db: Any, uid: str) -> list[str]:
        raise RuntimeError("mid-transaction")

    release = filestore.release_versions
    monkeypatch.setattr(filestore, "release_versions", failing)
    with pytest.raises(RuntimeError):
        await post("delete", chosen)
    monkeypatch.setattr(filestore, "release_versions", release)
    assert await query(app, "SELECT * FROM project_entries ORDER BY id") == rows_before
    assert await updated_at(app, project_id) == stamp

    used = (await get(client, "/api/storage")).json()["used_bytes"]
    db_file = data_dir / "bungalow.db"
    seen: list[int] = []
    real = filestore.unlink_blobs

    def watched(directory: Path, blob_ids: Any) -> int:
        ids = list(blob_ids)
        probe = sqlite3.connect(db_file)
        marks = ",".join("?" * len(ids))
        rows = probe.execute(f"SELECT COUNT(*) FROM file_blobs WHERE id IN ({marks})", ids)
        seen.append(rows.fetchone()[0])
        probe.close()
        return real(directory, ids)

    monkeypatch.setattr(filestore, "unlink_blobs", watched)
    deleted = await post("delete", [*chosen, *unknown])
    assert deleted.json() == {"deleted": 5, "gone": 4}  # sub went with docs, counted once
    assert seen == [0]  # unlinked after the commit
    assert (await get(client, "/api/storage")).json()["used_bytes"] == used - 15
    remaining = await query(app, "SELECT id FROM project_entries WHERE project_id = ?", project_id)
    assert remaining == [(outside["id"],)]
    assert blob_files(app) == {row[0] for row in await query(app, "SELECT id FROM file_blobs")}
    assert await updated_at(app, project_id) > stamp
    stamp = await updated_at(app, project_id)
    assert (await post("delete", chosen)).json() == {"deleted": 0, "gone": 6}
    assert await updated_at(app, project_id) == stamp


# --- versions --------------------------------------------------------------------


async def test_history_pages_newest_first_with_its_marks(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(filestore, "VERSIONS_PAGE", 2)
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"one", "a.txt")
    await upload(client, project_id, b"two", "a.txt", on_conflict="replace")
    await upload(client, project_id, b"one", "a.txt", on_conflict="replace")
    url = f"/api/projects/{project_id}/files/{entry['id']}/versions"
    first = (await get(client, url)).json()
    assert first["more"] is True
    assert [(v["number"], v["same_as_current"], v["frees_bytes"]) for v in first["versions"]] == [
        (3, True, 0),  # the latest never frees
        (2, False, 3),
    ]
    assert set(first["versions"][0]) == {
        *filestore._VERSION_FIELDS,
        "parent_version_id",
        "turn_base_version_id",
        "writer",
        "applied",
        "undone",
        "previous_id",
        "same_as_current",
        "frees_bytes",
        "chats_keeping",
    }
    assert [v["chats_keeping"] for v in first["versions"]] == [0, 0]
    older = (await get(client, f"{url}?before=2")).json()
    assert older["more"] is False
    # v1 shares its bytes with v3: deleting it frees nothing.
    assert [(v["number"], v["same_as_current"], v["frees_bytes"]) for v in older["versions"]] == [
        (1, True, 0)
    ]
    v2 = first["versions"][1]["id"]
    await execute(app, "UPDATE project_file_versions SET hidden_at = 't' WHERE id = ?", v2)
    shown = (await get(client, url)).json()
    assert [v["number"] for v in shown["versions"]] == [3, 1]
    assert shown["more"] is False
    listing = (await get(client, f"/api/projects/{project_id}/folders/root")).json()
    assert listing["entries"][0]["version_count"] == 2


async def test_restore_copies_a_version_onto_the_same_bytes(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    big = b"a" * (MIB + MIB // 2)
    entry = await upload(client, project_id, big, "big.txt")
    v1 = entry["latest"]
    current = await upload(client, project_id, b"small", "big.txt", on_conflict="replace")
    await put_limits(client, project_quota_mb=1)
    refused = await put_file(client, project_id, b"new bytes", "other.txt")
    assert refused.status_code == 507  # over the lowered quota, new bytes are refused
    blobs = len(blob_files(app))
    before = await updated_at(app, project_id)
    restored = await client.post(
        f"{version_url(project_id, entry['id'], v1['id'])}/restore",
        json={},
        headers=as_user("alice"),
    )
    assert restored.status_code == 201, restored.text  # while restore still works
    latest = restored.json()["entry"]["latest"]
    assert {k: latest[k] for k in ("number", "action", "restored_from", "size", "reader")} == {
        "number": 3,
        "action": "restored",
        "restored_from": 1,
        "size": len(big),
        "reader": "text",
    }
    assert (latest["text_chars"], latest["text_encoding"]) == (v1["text_chars"], "utf-8")
    assert latest["same_as_current"] is True
    assert restored.json()["entry"]["version_count"] == 3
    assert len(blob_files(app)) == blobs  # no bytes added
    assert await updated_at(app, project_id) > before
    rows = await versions_of(app, entry["id"])
    assert rows[0][2] == rows[2][2]  # v3 is v1's blob
    same = await client.post(
        f"{version_url(project_id, entry['id'], v1['id'])}/restore",
        json={},
        headers=as_user("alice"),
    )
    assert (same.status_code, same.json()["detail"]["error"]) == (422, "unchanged")
    small = current["latest"]["id"]
    await execute(app, "UPDATE project_file_versions SET hidden_at = 't' WHERE id = ?", small)
    hidden = await client.post(
        f"{version_url(project_id, entry['id'], small)}/restore", json={}, headers=as_user("alice")
    )
    assert (hidden.status_code, hidden.json()["detail"]) == (404, "version not found")
    await execute(app, "UPDATE project_file_versions SET hidden_at = NULL WHERE id = ?", small)
    monkeypatch.setattr(filestore, "VERSIONS_PER_FILE_MAX", 3)
    capped = await client.post(
        f"{version_url(project_id, entry['id'], small)}/restore", json={}, headers=as_user("alice")
    )
    assert capped.status_code == 422
    assert capped.json()["detail"]["error"] == "too_many_versions"
    assert capped.json()["detail"]["scope"] == "file"


async def test_deleting_versions_frees_only_unshared_bytes_and_hides_referenced_ones(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project_id = await new_project(client)
    data_dir = app.state.settings.data_dir
    entry = await upload(client, project_id, b"one", "a.txt")
    await upload(client, project_id, b"two", "a.txt", on_conflict="replace")
    await upload(client, project_id, b"one", "a.txt", on_conflict="replace")
    await upload(client, project_id, b"four", "a.txt", on_conflict="replace")
    v1, v2, v3, v4 = (row[0] for row in await versions_of(app, entry["id"]))
    blob = {row[0]: row[2] for row in await versions_of(app, entry["id"])}
    history_url = f"/api/projects/{project_id}/files/{entry['id']}/versions"

    async def frees() -> list[tuple[int, int]]:
        history = (await get(client, history_url)).json()["versions"]
        return [(v["number"], v["frees_bytes"]) for v in history]

    # The latest frees nothing even on bytes of its own; v1 and v3 share theirs.
    assert await frees() == [(4, 0), (3, 0), (2, 3), (1, 0)]
    latest = await delete(client, version_url(project_id, entry["id"], v4))
    assert (latest.status_code, latest.json()["detail"]["error"]) == (422, "latest_version")
    assert (await delete(client, version_url(project_id, entry["id"], v2))).status_code == 204
    assert not filestore.blob_path(data_dir, blob[v2]).exists()
    assert await query(app, "SELECT id FROM file_blobs WHERE id = ?", blob[v2]) == []
    assert (await delete(client, version_url(project_id, entry["id"], v1))).status_code == 204
    assert filestore.blob_path(data_dir, blob[v1]).exists()  # v3 still uses it
    # A version a sent attachment references is hidden, not refused — and
    # frees nothing; one only staged in a composer keeps nothing.
    assert await frees() == [(4, 0), (3, 3)]
    staged = await insert_byteless(data_dir, v3)
    assert await frees() == [(4, 0), (3, 3)]
    await insert_byteless(data_dir, v3, message_id=await insert_message(data_dir))
    assert await frees() == [(4, 0), (3, 0)]
    history = (await get(client, history_url)).json()["versions"]
    assert [v["chats_keeping"] for v in history] == [0, 1]
    assert (await delete(client, version_url(project_id, entry["id"], v3))).status_code == 204
    assert await query(app, "SELECT id FROM attachments WHERE id = ?", staged) == []
    rows = await versions_of(app, entry["id"])
    assert [(row[0], row[3] is not None) for row in rows] == [(v3, True), (v4, False)]
    assert filestore.blob_path(data_dir, blob[v3]).exists()
    history = (await get(client, history_url)).json()
    assert [v["id"] for v in history["versions"]] == [v4]
    again = await delete(client, version_url(project_id, entry["id"], v3))
    assert (again.status_code, again.json()["detail"]) == (404, "version not found")


async def test_deleting_all_older_versions_keeps_what_was_shown_as_current(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project_id = await new_project(client)
    data_dir = app.state.settings.data_dir
    entry = await upload(client, project_id, b"one", "a.txt")
    for data in (b"two", b"one", b"four", b"five"):
        await upload(client, project_id, data, "a.txt", on_conflict="replace")
    other = await upload(client, project_id, b"other", "b.txt")
    v1, v2, _, v4, v5 = (row[0] for row in await versions_of(app, entry["id"]))
    await insert_byteless(data_dir, v2, message_id=await insert_message(data_dir))
    base = f"/api/projects/{project_id}/files/{entry['id']}/versions"

    async def summary(older_than: str) -> httpx.Response:
        return await get(client, f"{base}/delete-summary?older_than={older_than}")

    async def remove(older_than: str) -> httpx.Response:
        return await delete(client, f"{base}?older_than={older_than}")

    def older(versions: int, size: int, freed: int, chats: int) -> dict[str, int]:
        return {"versions": versions, "bytes": size, "bytes_freed": freed, "chats_keeping": chats}

    assert (await summary(v1)).json() == older(0, 0, 0, 0)
    # v1 and v3 share "one"; v2 is kept by a chat, so it will be hidden and frees nothing.
    assert (await summary(v4)).json() == older(3, 6, 3, 1)
    assert (await summary(v5)).json() == older(4, 10, 7, 1)
    used = (await get(client, "/api/storage")).json()["used_bytes"]
    stamp = await updated_at(app, project_id)
    newer = await upload(client, project_id, b"six", "a.txt", on_conflict="replace")  # meanwhile
    after_upload = (await get(client, "/api/storage")).json()["used_bytes"]
    removed = await remove(v5)
    assert (removed.status_code, removed.json()) == (200, {"removed": 4})
    assert (await get(client, "/api/storage")).json()["used_bytes"] == after_upload - 7
    assert after_upload - used == len(b"six")
    rows = await versions_of(app, entry["id"])
    assert [(row[0], row[3] is not None) for row in rows] == [
        (v2, True),  # hidden, kept for its chat
        (v5, False),
        (newer["latest"]["id"], False),
    ]
    history = (await get(client, base)).json()["versions"]
    assert [v["number"] for v in history] == [6, 5]
    assert await updated_at(app, project_id) > stamp
    # The hidden v2 and its chat are no longer counted.
    assert (await summary(newer["latest"]["id"])).json() == older(1, 4, 4, 0)
    assert blob_files(app) == {row[0] for row in await query(app, "SELECT id FROM file_blobs")}
    # Nothing older: no write, no activity.
    stamp = await updated_at(app, project_id)
    snapshot = await query(app, "SELECT * FROM project_file_versions ORDER BY id")
    assert (await remove(v5)).json() == {"removed": 0}
    assert await updated_at(app, project_id) == stamp
    assert await query(app, "SELECT * FROM project_file_versions ORDER BY id") == snapshot
    # A hidden version, another file's, a missing one: not found.
    for older_than in (v2, other["latest"]["id"], filestore.new_id(), "delete-summary"):
        for response in (await summary(older_than), await remove(older_than)):
            assert (response.status_code, response.json()["detail"]) == (404, "version not found")
    missing = await get(client, f"{base}/delete-summary")
    assert missing.status_code == 422
    # No number is reused.
    latest = await upload(client, project_id, b"seven", "a.txt", on_conflict="replace")
    assert latest["latest"]["number"] == 7
    assert v1 not in {row[0] for row in await versions_of(app, entry["id"])}



async def test_the_older_versions_summary_tells_empty_versions_from_shared_ones(
    client: httpx.AsyncClient,
) -> None:
    project_id = await new_project(client)
    await upload(client, project_id, b"shared", "copy.txt")

    async def summary(content: bytes, name: str) -> dict[str, int]:
        await upload(client, project_id, content, name)
        latest = await upload(client, project_id, b"new", name, on_conflict="replace")
        base = f"/api/projects/{project_id}/files/{latest['id']}/versions"
        response = await get(client, f"{base}/delete-summary?older_than={latest['latest']['id']}")
        return response.json()

    # Neither frees a byte: one is empty, the other's bytes are copy.txt's too.
    assert await summary(b"", "draft.md") == {
        "versions": 1,
        "bytes": 0,
        "bytes_freed": 0,
        "chats_keeping": 0,
    }
    assert await summary(b"shared", "a.txt") == {
        "versions": 1,
        "bytes": 6,
        "bytes_freed": 0,
        "chats_keeping": 0,
    }


# --- download ----------------------------------------------------------------------


async def test_download_is_always_an_attachment_named_for_its_version(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"hello world", "notes.md")
    current = await upload(client, project_id, b"<html>x</html>", "notes.md", on_conflict="replace")
    v1, v2 = entry["latest"]["id"], current["latest"]["id"]
    response = await get(client, f"{version_url(project_id, entry['id'], v2)}/download")
    assert response.status_code == 200
    assert response.content == b"<html>x</html>"
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"].startswith('attachment; filename="notes.md"')
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    older = await get(client, f"{version_url(project_id, entry['id'], v1)}/download")
    assert older.content == b"hello world"
    assert 'filename="notes (version 1).md"' in older.headers["content-disposition"]
    ranged = await client.get(
        f"{version_url(project_id, entry['id'], v1)}/download",
        headers=as_user("alice") | {"Range": "bytes=0-4"},
    )
    assert (ranged.status_code, ranged.content) == (206, b"hello")
    blob_id = (await versions_of(app, entry["id"]))[0][2]
    filestore.blob_path(app.state.settings.data_dir, blob_id).unlink()
    gone = await get(client, f"{version_url(project_id, entry['id'], v1)}/download")
    assert (gone.status_code, gone.json()["detail"]) == (404, "file not found")


def test_version_names() -> None:
    assert filestore.version_name("notes.md", 2) == "notes (version 2).md"
    assert filestore.version_name("a.tar.gz", 3) == "a.tar (version 3).gz"
    assert filestore.version_name(".env", 4) == ".env (version 4)"
    assert filestore.version_name("README", 5) == "README (version 5)"


# --- text ----------------------------------------------------------------------------


async def test_the_text_preview_cuts_on_a_character_boundary_in_each_encoding(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(filestore, "TEXT_PREVIEW_MAX_BYTES", 10)
    project_id = await new_project(client)
    cases = [
        # (bytes, stored encoding, expected text within the first 10 bytes)
        ("aaaaaaaaaé and more".encode(), "utf-8", "aaaaaaaaa"),  # é straddles byte 10
        (b"\xef\xbb\xbf" + "abcdef€ and".encode(), "utf-8-bom", "abcdef"),
        ("abc\U0001f600 and more".encode("utf-16"), "utf-16", "abc"),  # a split pair
        ("ab and more".encode("utf-32"), "utf-32", "a"),
    ]
    for index, (data, encoding, expected) in enumerate(cases):
        entry = await upload(client, project_id, data, f"t{index}.txt")
        assert entry["latest"]["text_encoding"] == encoding
        url = latest_url(project_id, entry, "text")
        body = (await get(client, url)).json()
        assert body == {
            "text": expected,
            "truncated": True,
            "chars_total": entry["latest"]["text_chars"],
        }, encoding
    small = await upload(client, project_id, "été".encode(), "short.txt")
    body = (await get(client, latest_url(project_id, small, "text"))).json()
    assert body == {"text": "été", "truncated": False, "chars_total": 3}
    image = await upload(client, project_id, png_bytes(), "p.png")
    refused = await get(client, latest_url(project_id, image, "text"))
    assert refused.status_code == 422
    assert refused.json()["detail"]["error"] == "no_preview"
    assert refused.json()["detail"]["reader"] == "image"


# --- images --------------------------------------------------------------------------


async def test_the_image_preview_renders_once_and_is_touched_on_a_hit(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    data_dir = app.state.settings.data_dir
    entry = await upload(client, project_id, png_bytes((40, 30)), "photo.png")
    url = latest_url(project_id, entry, "image")
    blob_id = (await versions_of(app, entry["id"]))[0][2]
    calls: list[Any] = []
    real = filestore.write_image_rendition

    def counted(*args: Any) -> Path:
        calls.append(args)
        time.sleep(0.2)
        return real(*args)

    monkeypatch.setattr(filestore, "write_image_rendition", counted)
    first, second = await asyncio.gather(get(client, url), get(client, url))
    assert first.status_code == second.status_code == 200
    assert first.content == second.content
    assert len(calls) == 1  # coalesced onto one render
    assert first.headers["content-type"] == "image/png"
    assert first.headers["content-disposition"].startswith('inline; filename="photo.png"')
    assert first.headers["cache-control"] == "private, no-store"
    rendition = filestore.preview_dir(data_dir, blob_id) / "image-2048.png"
    assert rendition.is_file()
    assert (await get(client, url)).status_code == 200
    assert len(calls) == 1  # a hit
    stale = time.time() - 2 * filestore.CACHE_TOUCH_S
    os.utime(rendition, (stale, stale))
    await get(client, url)
    assert rendition.stat().st_mtime > stale + filestore.CACHE_TOUCH_S
    recent = time.time() - 60
    os.utime(rendition, (recent, recent))
    await get(client, url)
    assert rendition.stat().st_mtime == pytest.approx(recent, abs=1)  # once per CACHE_TOUCH_S
    # A copy at another size is replaced when the current one is written.
    rendition.rename(rendition.with_name("image-1024.png"))
    assert (await get(client, url)).status_code == 200
    assert len(calls) == 2
    assert sorted(p.name for p in rendition.parent.iterdir()) == ["image-2048.png"]
    photo = await upload(client, project_id, jpeg_bytes((8, 8)), "shot.jpg")
    jpeg = await get(client, latest_url(project_id, photo, "image"))
    assert jpeg.headers["content-type"] == "image/jpeg"
    assert app.state.renditions == {}


async def test_an_image_that_does_not_decode_is_preview_failed(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    broken = png_bytes((64, 64))[:60]  # the header parses, the pixels don't
    entry = await upload(client, project_id, broken, "broken.png")
    assert entry["latest"]["reader"] == "image"
    response = await get(client, latest_url(project_id, entry, "image"))
    assert response.status_code == 422
    assert response.json()["detail"]["error"] == "preview_failed"
    blob_id = (await versions_of(app, entry["id"]))[0][2]
    directory = filestore.preview_dir(app.state.settings.data_dir, blob_id)
    assert not directory.exists() or list(directory.iterdir()) == []
    text = await upload(client, project_id, b"words", "w.txt")
    refused = await get(client, latest_url(project_id, text, "image"))
    assert refused.json()["detail"] == {
        "error": "no_preview",
        "message": refused.json()["detail"]["message"],
        "reader": "text",
    }


async def test_previews_refuse_to_write_the_cache_on_low_disk(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    shown = await upload(client, project_id, png_bytes((9, 9)), "shown.png")
    fresh = await upload(client, project_id, png_bytes((7, 7)), "fresh.png")
    document = await upload(client, project_id, simple_pdf(1), "d.pdf")
    shown_url = latest_url(project_id, shown, "image")
    assert (await get(client, shown_url)).status_code == 200
    await put_limits(client, min_free_disk_mb=4096)
    disk(monkeypatch, 4096 * MIB - 1)
    for url in (
        latest_url(project_id, fresh, "image"),
        latest_url(project_id, document, "pages"),
    ):
        response = await get(client, url)
        assert response.status_code == 507, url
        assert response.json()["detail"]["error"] == "low_disk"
    assert (await get(client, shown_url)).status_code == 200  # a hit writes nothing
    disk(monkeypatch, 4096 * MIB + 1)  # the control
    fresh_url = latest_url(project_id, fresh, "image")
    assert (await get(client, fresh_url)).status_code == 200


async def test_renders_count_toward_the_cache_budget_and_a_miss_past_it_evicts_first(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The routes keep a running figure — the janitor's measurement plus
    what each render writes — and a miss while it is past the budget runs
    the janitor's eviction, in a thread, before rendering: on the image
    route and on the pages route."""
    janitor = app.state.store_janitor
    await wait_until(lambda: janitor["swept_at"] is not None)  # it measured an empty cache
    assert janitor["cache_reckoned"] == 0
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    photo = await upload(client, project_id, png_bytes((40, 30)), "photo.png")
    document = await upload(client, project_id, simple_pdf(1), "d.pdf")
    later = await upload(client, project_id, png_bytes((20, 20)), "later.png")
    blob: dict[str, str] = {}
    for entry in (photo, document, later):
        blob[entry["id"]] = (await versions_of(app, entry["id"]))[0][2]
    image = filestore.preview_dir(data_dir, blob[photo["id"]]) / "image-2048.png"
    pdf_set = filestore.pdf_set_dir(data_dir, blob[document["id"]], 2048, 20)
    fresh = filestore.preview_dir(data_dir, blob[later["id"]]) / "image-2048.png"
    # Each pass: whether it ran on the event loop, and whether the rendition
    # the miss is for was already written.
    evictions: list[tuple[bool, bool]] = []
    coming: list[Path] = []
    real_evict = filestore.evict_cache

    def evict(directory: Path) -> int:
        on_loop = threading.current_thread() is threading.main_thread()
        evictions.append((on_loop, coming[-1].exists()))
        return real_evict(directory)

    def backdate(path: Path) -> None:
        stamp = time.time() - 2 * 24 * 3600
        os.utime(path, (stamp, stamp))

    monkeypatch.setattr(filestore, "evict_cache", evict)
    assert (await get(client, latest_url(project_id, photo, "image"))).status_code == 200
    assert janitor["cache_reckoned"] == image.stat().st_size
    assert (await get(client, latest_url(project_id, document, "pages"))).status_code == 200
    set_bytes = sum(p.stat().st_size for p in pdf_set.iterdir())
    assert janitor["cache_reckoned"] == image.stat().st_size + set_bytes
    assert evictions == []  # under the budget: no pass
    # The PDF set was used longest ago; the budget leaves room for the photo only.
    backdate(pdf_set / "meta.json")
    monkeypatch.setattr(filestore, "CACHE_BUDGET_BYTES", janitor["cache_reckoned"] - 1)
    coming.append(fresh)
    assert (await get(client, latest_url(project_id, later, "image"))).status_code == 200
    assert evictions == [(False, False)]  # once, off the event loop, before the render
    assert not pdf_set.exists() and image.exists()
    assert janitor["cache_reckoned"] == image.stat().st_size + fresh.stat().st_size
    # Past the budget again, the PDF's miss evicts the photo, used longest ago.
    backdate(image)
    monkeypatch.setattr(filestore, "CACHE_BUDGET_BYTES", janitor["cache_reckoned"] - 1)
    coming.append(pdf_set)
    assert (await get(client, latest_url(project_id, document, "pages"))).status_code == 200
    assert evictions == [(False, False), (False, False)]
    assert not image.exists() and fresh.exists() and pdf_set.exists()
    set_bytes = sum(p.stat().st_size for p in pdf_set.iterdir())
    assert janitor["cache_reckoned"] == fresh.stat().st_size + set_bytes


# --- PDFs --------------------------------------------------------------------------------


async def pages(
    client: httpx.AsyncClient, project_id: str, entry: dict[str, Any], uid: str = "alice"
) -> httpx.Response:
    url = latest_url(project_id, entry, "pages")
    return await get(client, url, uid)


async def test_a_pdf_previews_its_first_pages_and_completes_its_page_count(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    data_dir = app.state.settings.data_dir
    entry = await upload(client, project_id, simple_pdf(3), "r.pdf")
    assert entry["latest"]["pdf_pages"] is None
    response = await pages(client, project_id, entry)
    assert response.status_code == 200, response.text
    assert response.json() == {"pages": 3, "total": 3, "limited": False}
    assert (await query(app, "SELECT pdf_pages FROM project_file_versions")) == [(3,)]
    base = version_url(project_id, entry["id"], entry["latest"]["id"])
    page = await get(client, f"{base}/pages/1")
    assert (page.status_code, page.headers["content-type"]) == (200, "image/png")
    assert page.headers["content-disposition"].startswith('inline; filename="r p1.png"')
    assert page.headers["cache-control"] == "private, no-store"
    assert (await get(client, f"{base}/pages/3")).status_code == 200
    for missing in (0, 4):
        response = await get(client, f"{base}/pages/{missing}")
        assert (response.status_code, response.json()["detail"]) == (404, "page not found")
    # A hit spawns no worker; a dedup'd copy of the bytes is completed from it.
    monkeypatch.setattr(pdf, "worker_argv", lambda *a: ["sh", "-c", "exit 3"])
    twin = await upload(client, project_id, simple_pdf(3), "twin.pdf")
    assert twin["latest"]["pdf_pages"] is None
    assert (await pages(client, project_id, twin)).json()["pages"] == 3
    assert await query(
        app, "SELECT pdf_pages FROM project_file_versions WHERE entry_id = ?", twin["id"]
    ) == [(3,)]
    blob_id = (await versions_of(app, entry["id"]))[0][2]
    directory = filestore.preview_dir(data_dir, blob_id)
    assert sorted(p.name for p in directory.iterdir()) == ["pdf-2048-20"]


async def test_a_long_pdf_is_limited_to_the_page_cap_and_a_new_cap_replaces_the_set(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    await put_limits(client, pdf_max_pages=4)
    entry = await upload(client, project_id, simple_pdf(6), "long.pdf")
    assert (await pages(client, project_id, entry)).json() == {
        "pages": 4,
        "total": 6,
        "limited": True,
    }
    assert await query(app, "SELECT pdf_pages FROM project_file_versions") == [(6,)]
    blob_id = (await versions_of(app, entry["id"]))[0][2]
    directory = filestore.preview_dir(app.state.settings.data_dir, blob_id)
    set_dir = directory / "pdf-2048-4"
    assert sorted(p.name for p in set_dir.iterdir()) == [
        "meta.json",
        *(f"page-{n:04d}.png" for n in range(1, 5)),
    ]
    base = version_url(project_id, entry["id"], entry["latest"]["id"])
    assert (await get(client, f"{base}/pages/5")).status_code == 404
    await put_limits(client, pdf_max_pages=5)
    assert (await get(client, f"{base}/pages/1")).status_code == 404  # not rendered at 5 yet
    assert (await pages(client, project_id, entry)).json()["pages"] == 5
    assert sorted(p.name for p in directory.iterdir()) == ["pdf-2048-5"]


async def test_a_heavy_pdf_previews_only_the_pages_within_the_set_byte_cap(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tiny crafted PDF can render to thousands of times its size: the
    set stops after the page that takes it past ``PREVIEW_SET_MAX_BYTES``,
    and the answer says the preview is limited."""
    monkeypatch.setattr(filestore, "PREVIEW_SET_MAX_BYTES", 1)
    project_id = await new_project(client)
    entry = await upload(client, project_id, simple_pdf(3), "heavy.pdf")
    response = await pages(client, project_id, entry)
    assert response.json() == {"pages": 1, "total": 3, "limited": True}
    assert await query(app, "SELECT pdf_pages FROM project_file_versions") == [(3,)]
    blob_id = (await versions_of(app, entry["id"]))[0][2]
    set_dir = filestore.pdf_set_dir(app.state.settings.data_dir, blob_id, 2048, 20)
    assert sorted(p.name for p in set_dir.iterdir()) == ["meta.json", "page-0001.png"]
    base = version_url(project_id, entry["id"], entry["latest"]["id"])
    assert (await get(client, f"{base}/pages/1")).status_code == 200
    assert (await get(client, f"{base}/pages/2")).status_code == 404
    assert (await pages(client, project_id, entry)).json()["pages"] == 1  # a hit


async def test_an_encrypted_or_unreadable_pdf_becomes_stored_at_its_first_preview(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    locked = await upload(client, project_id, encrypted_pdf(), "locked.pdf")
    junk = await upload(client, project_id, b"%PDF-1.4\nnot a document", "junk.pdf")
    assert locked["latest"]["reader"] == junk["latest"]["reader"] == "pdf"
    for entry, note in ((locked, "pdf_encrypted"), (junk, "pdf_unreadable")):
        response = await pages(client, project_id, entry)
        assert response.status_code == 422
        assert response.json()["detail"]["error"] == "no_preview"
        assert response.json()["detail"]["reader"] == "stored"
        rows = await query(
            app,
            "SELECT reader, reader_note FROM project_file_versions WHERE entry_id = ?",
            entry["id"],
        )
        assert rows == [("stored", note)]
        again = await pages(client, project_id, entry)
        assert again.json()["detail"]["reader"] == "stored"
        fetched = (await get(client, f"/api/projects/{project_id}/files/{entry['id']}")).json()
        assert fetched["entry"]["latest"]["reader_note"] == note
    cache = app.state.settings.data_dir / "cache" / "previews"
    assert [p for p in cache.rglob("*") if p.is_file()] == []


async def test_a_worker_failure_leaves_the_version_as_it_was(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    entry = await upload(client, project_id, simple_pdf(1), "r.pdf")
    monkeypatch.setattr(pdf, "worker_argv", lambda *a: ["sleep", "30"])
    monkeypatch.setattr(pdf, "RENDER_TIMEOUT_S", 0.3)
    response = await pages(client, project_id, entry)
    assert response.status_code == 422
    assert response.json()["detail"]["error"] == "preview_failed"
    assert await query(app, "SELECT reader, pdf_pages FROM project_file_versions") == [
        ("pdf", None)
    ]
    cache = app.state.settings.data_dir / "cache" / "previews"
    assert [p for p in cache.rglob("*") if p.name != cache.name and p.is_file()] == []
    assert not any(p.name.startswith(".tmp-") for p in cache.rglob("*"))
    assert app.state.renditions == {}
    monkeypatch.setattr(pdf, "worker_argv", lambda *a: ["sh", "-c", "echo garbage"])
    assert (await pages(client, project_id, entry)).json()["detail"]["error"] == "preview_failed"


def slow_worker(monkeypatch: pytest.MonkeyPatch, delay: float, spawns: list[str]) -> None:
    real = pdf.worker_argv

    def slow(source: Path, out_dir: Path, max_dim: int, max_pages: int, *mode: Any) -> list[str]:
        spawns.append(source.name)
        argv = real(source, out_dir, max_dim, max_pages, *mode)
        return ["sh", "-c", f'sleep {delay}; exec "$@"', "sh", *argv]

    monkeypatch.setattr(pdf, "worker_argv", slow)


async def test_a_render_outlives_the_viewer_that_asked_and_serves_the_next(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    entry = await upload(client, project_id, simple_pdf(1), "r.pdf")
    spawns: list[str] = []
    slow_worker(monkeypatch, 0.5, spawns)
    first = asyncio.create_task(pages(client, project_id, entry))
    await wait_until(lambda: bool(app.state.renditions))
    first.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first
    assert app.state.renditions  # still rendering
    second = await pages(client, project_id, entry)
    assert second.status_code == 200, second.text
    assert second.json()["pages"] == 1
    assert len(spawns) == 1
    assert await query(app, "SELECT pdf_pages FROM project_file_versions") == [(1,)]
    assert app.state.renditions == {}


async def test_one_persons_renders_never_hold_both_render_slots(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two of Alice's renders start first; Bob's, started after, still
    runs beside Alice's first instead of waiting behind both — her second
    queues on her decode gate, not on a render slot."""
    alice = await new_project(client)
    bob = await new_project(client, uid="bob")
    one = await upload(client, alice, simple_pdf(1), "one.pdf")
    two = await upload(client, alice, simple_pdf(2), "two.pdf")
    his = await upload(client, bob, simple_pdf(3), "his.pdf", uid="bob")
    spawns: list[str] = []
    slow_worker(monkeypatch, 0.6, spawns)
    finished: list[str] = []

    async def timed(label: str, project_id: str, entry: dict[str, Any], uid: str) -> None:
        response = await pages(client, project_id, entry, uid)
        assert response.status_code == 200, response.text
        finished.append(label)

    hers = [
        asyncio.create_task(timed("alice-1", alice, one, "alice")),
        asyncio.create_task(timed("alice-2", alice, two, "alice")),
    ]
    await wait_until(lambda: len(app.state.renditions) == 2)
    await asyncio.sleep(0.05)
    await asyncio.gather(*hers, timed("bob", bob, his, "bob"))
    assert finished[-1] != "bob", finished
    assert len(spawns) == 3


async def test_shutdown_cancels_a_render_in_flight(
    tmp_path: Path, fake_openai: FakeOpenAI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pdf, "worker_argv", lambda *a: ["sleep", "30"])
    application = create_app(make_settings(tmp_path / "data"), transport=fake_openai.transport)
    async with application.router.lifespan_context(application):
        await set_project_mode(application, True)
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            project_id = await new_project(client)
            entry = await upload(client, project_id, simple_pdf(1), "r.pdf")
            request = asyncio.create_task(pages(client, project_id, entry))
            await wait_until(lambda: bool(application.state.renditions))
            render = next(iter(application.state.renditions.values()))
            started = time.monotonic()
    assert render.cancelled()
    assert time.monotonic() - started < 5  # the child was killed, not waited out
    # The viewer still waiting is a test artefact: uvicorn closes requests
    # before the lifespan's shutdown half runs.
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await request


# --- the worker's first mode -------------------------------------------------------


async def test_the_worker_renders_the_first_pages_of_a_long_file(tmp_path: Path) -> None:
    source = tmp_path / "long.pdf"
    source.write_bytes(simple_pdf(5))
    out = tmp_path / "pages"
    out.mkdir()
    assert await pdf.render_file_first(source, out, max_dim=64, max_pages=2) == (2, 5)
    assert sorted(p.name for p in out.iterdir()) == ["page-0001.png", "page-0002.png"]
    short = tmp_path / "short"
    short.mkdir()
    assert await pdf.render_file_first(source, short, max_dim=64, max_pages=20) == (5, 5)
    locked = tmp_path / "locked.pdf"
    locked.write_bytes(encrypted_pdf())
    with pytest.raises(pdf.PdfRefused) as refused:
        await pdf.render_file_first(locked, tmp_path / "x", max_dim=64, max_pages=2)
    assert refused.value.code == "encrypted"


async def test_the_worker_stops_after_the_page_that_passes_the_byte_cap(tmp_path: Path) -> None:
    source = tmp_path / "long.pdf"
    source.write_bytes(simple_pdf(5))
    every = tmp_path / "every"
    every.mkdir()
    assert await pdf.render_file_first(source, every, max_dim=64, max_pages=5) == (5, 5)
    first = (every / "page-0001.png").stat().st_size
    for cap, rendered in ((first - 1, 1), (first, 2), (10 * first, 5)):
        out = tmp_path / f"cap-{cap}"
        out.mkdir()
        got = await pdf.render_file_first(source, out, max_dim=64, max_pages=5, max_bytes=cap)
        assert got == (rendered, 5), cap
        assert len(list(out.iterdir())) == rendered


async def test_worker_failures_are_their_own_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "a.pdf"
    source.write_bytes(simple_pdf(1))
    for argv in (["sh", "-c", "exit 3"], ["sh", "-c", "echo not json"], ["sh", "-c", "echo 5"]):
        monkeypatch.setattr(pdf, "worker_argv", lambda *a, argv=argv: argv)
        with pytest.raises(pdf.PdfWorkerFailed):
            await pdf.render_file_first(source, tmp_path, max_dim=64, max_pages=2)
    # A verdict claiming pages that aren't there.
    monkeypatch.setattr(
        pdf, "worker_argv", lambda *a: ["sh", "-c", 'echo \'{"pages": 2, "total": 2}\'']
    )
    with pytest.raises(pdf.PdfWorkerFailed):
        await pdf.render_file_first(source, tmp_path, max_dim=64, max_pages=2)
    monkeypatch.setattr(pdf, "worker_argv", lambda *a: ["sleep", "30"])
    started = time.monotonic()
    with pytest.raises(pdf.PdfWorkerFailed):
        await pdf.render_file_first(source, tmp_path, max_dim=64, max_pages=2, wall_s=0.2)
    assert time.monotonic() - started < 5
    # The attachment path still reads every failure as unreadable.
    with pytest.raises(pdf.PdfRefused) as caught:
        await pdf.render_pages(simple_pdf(1), max_dim=64, max_pages=2, timeout_s=0.2)
    assert caught.value.code == "unreadable"
