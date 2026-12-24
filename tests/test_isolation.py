"""Isolation suite: user A can never see user B's anything.

Cross-user access to every conversation route is 404 (never 403 — a foreign
conversation is indistinguishable from a missing one), lists never leak, and
admin group membership grants no read path into another user's history.
Within one user's file store, an id under the wrong file or project is the
same 404. DB-level guards (uid keying + FKs actually ON) stay at the top.
"""

import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import as_admin, as_user, png_bytes, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from pdf_fixtures import simple_pdf
from test_files_routes import upload
from test_files_upload import blob_files, new_project, put_file

from bungalow import filestore
from bungalow.db import connect, run_migrations

JSON = {"Content-Type": "application/json"}


async def make_conversation(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model"},
        headers=headers,
    )
    assert response.status_code == 201
    return response.json()["id"]


# --- DB-level guards ---------------------------------------------------------


async def test_foreign_keys_enforced_per_connection(tmp_path: Path) -> None:
    db_file = tmp_path / "t.db"
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at)"
                " VALUES ('m1', 'no-such-conversation', 'user', 'x', '2026-01-01T00:00:00Z')"
            )
    finally:
        await db.close()


async def test_conversations_are_uid_keyed(tmp_path: Path) -> None:
    db_file = tmp_path / "t.db"
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            # user_uid references users(uid): a conversation cannot exist
            # without an owner row.
            await db.execute(
                "INSERT INTO conversations"
                " (id, user_uid, endpoint_id, model, title, created_at, updated_at)"
                " VALUES ('c1', 'ghost', 'e1', 'm', 't', '2026-01-01', '2026-01-01')"
            )
    finally:
        await db.close()


# --- cross-user HTTP isolation ----------------------------------------------


async def test_cross_user_access_is_404_on_every_route(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client, as_user("alice"))
    upstream_calls_before = len(fake_openai.requests)

    bob = as_user("bob")
    attempts = [
        await client.get(f"/api/conversations/{conversation_id}", headers=bob),
        await client.get(f"/api/conversations/{conversation_id}/availability", headers=bob),
        await client.put(
            f"/api/conversations/{conversation_id}", json={"title": "mine now"}, headers=bob
        ),
        await client.post(
            f"/api/conversations/{conversation_id}/messages",
            json={"content": "injected"},
            headers=bob,
        ),
        await client.delete(f"/api/conversations/{conversation_id}", headers=bob | JSON),
    ]
    for response in attempts:
        assert response.status_code == 404  # never 403, never 2xx

    # Nothing reached upstream, and nothing about the conversation changed.
    assert len(fake_openai.requests) == upstream_calls_before
    response = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    assert response.status_code == 200
    detail = response.json()
    assert detail["title"] == "New conversation"
    assert detail["messages"] == []


async def test_lists_never_leak(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    alice_ids = {
        await make_conversation(client, as_user("alice")),
        await make_conversation(client, as_user("alice")),
    }
    bob_ids = {await make_conversation(client, as_user("bob"))}

    response = await client.get("/api/conversations", headers=as_user("alice"))
    assert {c["id"] for c in response.json()} == alice_ids
    response = await client.get("/api/conversations", headers=as_user("bob"))
    assert {c["id"] for c in response.json()} == bob_ids
    response = await client.get("/api/conversations", headers=as_user("carol"))
    assert response.json() == []


async def test_admin_has_no_read_path_into_others_conversations(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client, as_user("alice"))

    root = as_admin("root")
    response = await client.get(f"/api/conversations/{conversation_id}", headers=root)
    assert response.status_code == 404
    response = await client.get(f"/api/conversations/{conversation_id}/availability", headers=root)
    assert response.status_code == 404
    response = await client.delete(f"/api/conversations/{conversation_id}", headers=root | JSON)
    assert response.status_code == 404

    response = await client.get("/api/conversations", headers=root)
    assert response.json() == []

    # Alice's conversation survived the admin's attempts untouched.
    response = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    assert response.status_code == 200


# --- the project file store (M9.2a) -------------------------------------------


async def test_uploads_never_cross_users(app: FastAPI, client: httpx.AsyncClient) -> None:
    """Another user's project, or another user's folder under my own
    project, is a 404; the same bytes from two users are two blobs."""
    projects = {}
    for uid in ("alice", "bob"):
        response = await client.post("/api/projects", json={"name": "P"}, headers=as_user(uid))
        projects[uid] = response.json()["id"]

    async def put(uid: str, project_id: str, folder_id: str | None = None) -> httpx.Response:
        return await client.post(
            f"/api/projects/{project_id}/files",
            content=b"same bytes",
            params={"folder_id": folder_id} if folder_id else {},
            headers=as_user(uid)
            | {
                "Content-Type": "application/octet-stream",
                "X-Bungalow-Upload": "1",
                "X-Bungalow-Filename": "a.txt",
            },
        )

    foreign = await put("bob", projects["alice"])
    assert foreign.status_code == 404
    assert foreign.json()["detail"] == "project not found"
    db = await connect(app.state.settings.data_dir / "bungalow.db")
    try:
        bobs_folder = filestore.new_id()
        await db.execute(
            "INSERT INTO project_entries (id, project_id, owner_uid, parent_id, kind, name,"
            " name_key, created_at, updated_at) VALUES (?, ?, 'bob', NULL, 'folder', 'd', 'd',"
            " 't', 't')",
            (bobs_folder, projects["bob"]),
        )
        await db.commit()
    finally:
        await db.close()
    smuggled = await put("alice", projects["alice"], bobs_folder)
    assert smuggled.status_code == 404
    assert smuggled.json()["detail"] == "folder not found"
    for uid in ("alice", "bob"):
        response = await put(uid, projects[uid])
        assert response.status_code == 201, response.text
        assert response.json()["deduped"] is False
    db = await connect(app.state.settings.data_dir / "bungalow.db")
    try:
        cursor = await db.execute("SELECT owner_uid, sha256 FROM file_blobs ORDER BY owner_uid")
        rows = [tuple(row) for row in await cursor.fetchall()]
    finally:
        await db.close()
    assert [owner for owner, _ in rows] == ["alice", "bob"]
    assert rows[0][1] == rows[1][1]
    storage = await client.get("/api/storage", headers=as_user("carol"))
    assert storage.json()["used_bytes"] == 0


async def test_every_file_route_is_a_404_across_users(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Bob can reach nothing of Alice's: her project, her folder or file,
    her version — not even her version id under a file of his own — is the
    same 404 as a missing one, reading or writing, and nothing of hers
    changes. His dry-run check against the same names sees only his own."""
    alice, bob = as_user("alice"), as_user("bob")
    stream = {"Content-Type": "application/octet-stream", "X-Bungalow-Upload": "1"}

    async def project(headers: dict[str, str]) -> str:
        response = await client.post("/api/projects", json={"name": "P"}, headers=headers)
        return response.json()["id"]

    async def upload(
        project_id: str, headers: dict[str, str], name: str, data: bytes
    ) -> dict[str, Any]:
        response = await client.post(
            f"/api/projects/{project_id}/files",
            content=data,
            headers=headers | stream | {"X-Bungalow-Filename": name},
        )
        assert response.status_code == 201, response.text
        return response.json()["entry"]

    hers = await project(alice)
    folder = (
        await client.post(f"/api/projects/{hers}/folders", json={"name": "docs"}, headers=alice)
    ).json()
    text = await upload(hers, alice, "a.txt", b"one")
    text = (
        await client.post(
            f"/api/projects/{hers}/files",
            content=b"two",
            params={"on_conflict": "replace"},
            headers=alice | stream | {"X-Bungalow-Filename": "a.txt"},
        )
    ).json()["entry"]
    image = await upload(hers, alice, "p.png", png_bytes((5, 5)))
    document = await upload(hers, alice, "d.pdf", simple_pdf(1))
    his = await project(bob)
    his_file = await upload(his, bob, "mine.txt", b"mine")
    older = (
        await client.get(f"/api/projects/{hers}/files/{text['id']}/versions", headers=alice)
    ).json()["versions"][1]["id"]
    newest = text["latest"]["id"]

    def version(entry: dict[str, Any], route: str = "") -> str:
        return f"/api/projects/{hers}/files/{entry['id']}/versions/{entry['latest']['id']}{route}"

    files = f"/api/projects/{hers}"
    attempts = [
        ("GET", f"{files}/folders", None),
        ("GET", f"{files}/folders/root", None),
        ("GET", f"{files}/folders/{folder['id']}", None),
        ("POST", f"{files}/folders", {"name": "x"}),
        ("POST", f"{files}/files/check", {"folder_id": None, "dirs": ["docs"], "files": []}),
        ("GET", f"{files}/files/{text['id']}", None),
        ("PUT", f"{files}/entries/{text['id']}", {"name": "stolen.txt"}),
        ("GET", f"{files}/entries/{folder['id']}/delete-summary", None),
        ("DELETE", f"{files}/entries/{text['id']}", None),
        ("GET", f"{files}/files/{text['id']}/versions", None),
        ("POST", f"{files}/files/{text['id']}/versions/{older}/restore", {}),
        ("DELETE", f"{files}/files/{text['id']}/versions/{older}", None),
        ("GET", version(text, "/download"), None),
        ("GET", version(text, "/text"), None),
        ("GET", version(image, "/image"), None),
        ("GET", version(document, "/pages"), None),
        ("GET", version(document, "/pages/1"), None),
        ("GET", f"{files}/delete-summary", None),
        ("POST", f"{files}/entries/move", {"ids": [text["id"]], "to": None}),
        ("POST", f"{files}/entries/delete-summary", {"ids": [folder["id"]]}),
        ("POST", f"{files}/entries/delete", {"ids": [text["id"]]}),
        ("GET", f"{files}/files/{text['id']}/versions/delete-summary?older_than={newest}", None),
        ("DELETE", f"{files}/files/{text['id']}/versions?older_than={newest}", None),
    ]
    # Alice's ids under Bob's own project and file.
    mine = f"/api/projects/{his}"
    attempts += [
        ("POST", f"{mine}/entries/move", {"ids": [], "to": folder["id"]}),
        ("GET", f"{mine}/files/{his_file['id']}/versions/delete-summary?older_than={newest}", None),
        ("DELETE", f"{mine}/files/{his_file['id']}/versions?older_than={newest}", None),
        ("GET", f"{mine}/folders/{folder['id']}", None),
        ("POST", f"{mine}/folders", {"parent_id": folder["id"], "name": "x"}),
        ("POST", f"{mine}/files/check", {"folder_id": folder["id"], "dirs": [], "files": []}),
        ("GET", f"{mine}/files/{text['id']}", None),
        ("PUT", f"{mine}/entries/{folder['id']}", {"name": "stolen"}),
        ("DELETE", f"{mine}/entries/{folder['id']}", None),
        ("GET", f"{mine}/entries/{text['id']}/delete-summary", None),
        ("GET", f"{mine}/files/{his_file['id']}/versions/{older}/download", None),
        ("GET", f"{mine}/files/{his_file['id']}/versions/{text['latest']['id']}/text", None),
        ("POST", f"{mine}/files/{his_file['id']}/versions/{older}/restore", {}),
        ("DELETE", f"{mine}/files/{his_file['id']}/versions/{older}", None),
    ]
    for method, path, body in attempts:
        response = await client.request(
            method, path, json=body, headers=bob | {"Content-Type": "application/json"}
        )
        assert response.status_code == 404, (method, path, response.text)
    # Alice's ids sent to Bob's own project are gone, the same as missing ones.
    hers_ids = [folder["id"], text["id"], image["id"], document["id"]]
    for route in ("move", "delete-summary", "delete"):
        body = {"ids": hers_ids, "to": None}
        response = await client.post(f"{mine}/entries/{route}", json=body, headers=bob)
        assert response.status_code == 200, route
        answer = response.json()
        assert answer.pop("gone") == 4 and set(answer.values()) == {0}, route

    # Nothing of Alice's changed.
    listing = (await client.get(f"{files}/folders/root", headers=alice)).json()
    assert sorted(e["name"] for e in listing["entries"]) == ["a.txt", "d.pdf", "docs", "p.png"]
    history = (await client.get(f"{files}/files/{text['id']}/versions", headers=alice)).json()
    assert len(history["versions"]) == 2
    # Bob's own folder list holds nothing of hers.
    assert (await client.get(f"{mine}/folders", headers=bob)).json() == {"folders": []}
    # Bob's check on his own project with Alice's names: nothing of hers shows.
    plan = await client.post(
        f"{mine}/files/check",
        json={"folder_id": None, "dirs": ["docs"], "files": [{"dir": "", "name": "a.txt"}]},
        headers=bob,
    )
    assert plan.json() == {
        "dirs": [{"state": "new"}],
        "files": [{"state": "new"}],
        "new_entries": 2,
        "project_entries": 1,
    }
    assert app.state.renditions == {}
    assert not (app.state.settings.data_dir / filestore.CACHE_DIR).exists()  # nothing rendered


async def test_file_routes_hold_ids_to_their_own_file_and_project(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Within one person's store: a version of one file under another file,
    and an entry of one project under another project, are the same 404 as
    a missing one — reading or writing — and neither file nor project
    changes. The owner check can't catch these; the file and project
    checks must."""
    alice = as_user("alice") | JSON
    here = await new_project(client)
    there = await new_project(client, name="Q")
    folder = (
        await client.post(f"/api/projects/{here}/folders", json={"name": "docs"}, headers=alice)
    ).json()
    single = await upload(client, here, b"one", "a.txt")
    await upload(client, here, b"two", "b.txt")
    double = await upload(client, here, b"three", "b.txt", on_conflict="replace")
    image = await upload(client, here, png_bytes((5, 5)), "p.png")
    document = await upload(client, here, simple_pdf(1), "d.pdf")
    await upload(client, there, b"q", "q.txt")
    history = f"/api/projects/{here}/files/{double['id']}/versions"
    older = (await client.get(history, headers=alice)).json()["versions"][1]["id"]
    blobs = blob_files(app)

    def under(entry: dict[str, Any], owner: dict[str, Any], route: str = "") -> str:
        """``owner``'s latest version under ``entry``'s URL."""
        version = owner["latest"]["id"]
        return f"/api/projects/{here}/files/{entry['id']}/versions/{version}{route}"

    elsewhere = f"/api/projects/{there}"
    theirs = f"{elsewhere}/files/{double['id']}/versions"
    attempts = [
        ("GET", under(double, single, "/download"), None),
        ("GET", under(double, single, "/text"), None),
        ("GET", under(double, image, "/image"), None),
        ("GET", under(double, document, "/pages"), None),
        ("GET", under(double, document, "/pages/1"), None),
        ("POST", under(double, single, "/restore"), {}),
        ("DELETE", under(double, single), None),
        ("GET", f"{elsewhere}/files/{single['id']}", None),
        ("GET", f"{elsewhere}/folders/{folder['id']}", None),
        ("PUT", f"{elsewhere}/entries/{single['id']}", {"name": "moved.txt"}),
        ("PUT", f"{elsewhere}/entries/{folder['id']}", {"name": "moved"}),
        ("GET", f"{elsewhere}/entries/{single['id']}/delete-summary", None),
        ("DELETE", f"{elsewhere}/entries/{single['id']}", None),
        ("DELETE", f"{elsewhere}/entries/{folder['id']}", None),
        ("POST", f"{elsewhere}/folders", {"parent_id": folder["id"], "name": "x"}),
        ("POST", f"{elsewhere}/files/check", {"folder_id": folder["id"], "dirs": ["x"]}),
        ("GET", f"{elsewhere}/files/{double['id']}/versions", None),
        ("GET", f"{elsewhere}/files/{double['id']}/versions/{older}/download", None),
        ("POST", f"{elsewhere}/files/{double['id']}/versions/{older}/restore", {}),
        ("DELETE", f"{elsewhere}/files/{double['id']}/versions/{older}", None),
        ("POST", f"{elsewhere}/entries/move", {"ids": [], "to": folder["id"]}),
        ("GET", f"{history}/delete-summary?older_than={single['latest']['id']}", None),
        ("DELETE", f"{history}?older_than={single['latest']['id']}", None),
        ("GET", f"{theirs}/delete-summary?older_than={older}", None),
        ("DELETE", f"{theirs}?older_than={older}", None),
        ("POST", under(double, single, "/attach"), {"endpoint_id": "e", "model": "m"}),
        ("POST", f"{theirs}/{older}/attach", {"endpoint_id": "e", "model": "m"}),
    ]
    for method, path, body in attempts:
        response = await client.request(method, path, json=body, headers=alice)
        assert response.status_code == 404, (method, path, response.text)
    # This project's ids sent to the other project are gone there.
    here_ids = [single["id"], folder["id"]]
    for route in ("move", "delete-summary", "delete"):
        body = {"ids": here_ids, "to": None}
        response = await client.post(f"{elsewhere}/entries/{route}", json=body, headers=alice)
        assert (response.status_code, response.json()["gone"]) == (200, 2), route
    smuggled = await put_file(client, there, b"x", "x.txt", folder_id=folder["id"])
    assert (smuggled.status_code, smuggled.json()["detail"]) == (404, "folder not found")

    listing = (await client.get(f"/api/projects/{here}/folders/root", headers=alice)).json()
    counts = {e["name"]: e.get("version_count") for e in listing["entries"]}
    assert counts == {"docs": None, "a.txt": 1, "b.txt": 2, "d.pdf": 1, "p.png": 1}
    assert listing["entries"][1]["latest"] == single["latest"]
    theirs = (await client.get(f"{elsewhere}/folders/root", headers=alice)).json()
    assert [e["name"] for e in theirs["entries"]] == ["q.txt"]
    # Each project's folder list is its own.
    assert (await client.get(f"{elsewhere}/folders", headers=alice)).json() == {"folders": []}
    tree = (await client.get(f"/api/projects/{here}/folders", headers=alice)).json()
    assert tree == {
        "folders": [
            {"id": folder["id"], "name": "docs", "parent_id": None, "changed_unseen": False}
        ]
    }
    assert blob_files(app) == blobs
    assert not (app.state.settings.data_dir / filestore.CACHE_DIR).exists()  # nothing rendered


async def test_attaching_never_crosses_users(app: FastAPI, client: httpx.AsyncClient) -> None:
    """Bob can attach nothing of Alice's — her project, file or version, or
    his own file to her chat — and can't fetch the row she attached: the
    same 404 as a missing one, and nothing is written."""
    await seed_model(app)
    target = {"endpoint_id": "ep-1", "model": "test-model"}
    alices = await new_project(client)
    bobs = await new_project(client, uid="bob")
    hers = await upload(client, alices, b"hers", "h.txt")
    his = await upload(client, bobs, b"his", "b.txt", uid="bob")
    chat = await client.post(
        "/api/conversations", json={**target, "project_id": alices}, headers=as_user("alice")
    )
    her_chat = chat.json()["id"]
    bob = as_user("bob") | JSON
    for project_id, file_id, version_id, body in (
        (alices, hers["id"], hers["latest"]["id"], target),
        (bobs, hers["id"], hers["latest"]["id"], target),
        (bobs, his["id"], hers["latest"]["id"], target),
        (bobs, his["id"], his["latest"]["id"], {"conversation_id": her_chat}),
    ):
        response = await client.post(
            f"/api/projects/{project_id}/files/{file_id}/versions/{version_id}/attach",
            json=body,
            headers=bob,
        )
        assert response.status_code == 404, (project_id, file_id, version_id, response.text)
    db = await connect(app.state.settings.data_dir / "bungalow.db")
    try:
        cursor = await db.execute("SELECT COUNT(*) FROM attachments")
        assert (await cursor.fetchone())[0] == 0
    finally:
        await db.close()
    attached = await client.post(
        f"/api/projects/{alices}/files/{hers['id']}/versions/{hers['latest']['id']}/attach",
        json={"conversation_id": her_chat},
        headers=as_user("alice") | JSON,
    )
    assert attached.status_code == 201, attached.text
    row_id = attached.json()["id"]
    foreign = await client.get(f"/api/attachments/{row_id}", headers=as_user("bob"))
    assert (foreign.status_code, foreign.json()) == (404, {"detail": "attachment not found"})
    mine = await client.get(f"/api/attachments/{row_id}", headers=as_user("alice"))
    assert (mine.status_code, mine.content) == (200, b"hers")
