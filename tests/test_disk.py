"""The admin's disk page, its figures: each person's space by mode against
the files on disk (unsent uploads and a PDF's pages under Simple Mode, each
blob once under Project Mode, identical bytes counted for each of their
owners), the people listed and the others counted, the app-wide figures,
the exact wire shapes, sizes only — and every disk route admin only and
strict about its bodies."""

import json
import os
import shutil
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest
from conftest import (
    AMPLE_FREE_BYTES,
    UPLOAD_HEADERS,
    as_admin,
    as_user,
    seed_model,
    upload_attachment,
)
from fastapi import FastAPI
from pdf_fixtures import simple_pdf
from test_attachments import wait_until
from test_copies import plant_copy
from test_files_upload import execute, new_project, put_file, query

from bungalow import attachments, copies, disk, filestore
from bungalow.db import connect, db_path

MIB = 1024 * 1024
OLD = "2026-06-01T12:00:00.000000+00:00"

USER_KEYS = {"uid", "username", "simple_bytes", "project_bytes"}
APP_KEYS = {
    "data_free_bytes",
    "min_free_bytes",
    "low_disk",
    "cache_bytes",
    "copies_bytes",
    "cache_measured_at",
    "database_bytes",
    "janitor_brake",
    "strays",
}


async def new_chat(
    client: httpx.AsyncClient,
    project_id: str | None = None,
    uid: str = "alice",
    title: str | None = None,
) -> str:
    body: dict[str, Any] = {"endpoint_id": "ep-1", "model": "test-model"}
    if project_id is not None:
        body["project_id"] = project_id
    if title is not None:
        body["title"] = title
    response = await client.post("/api/conversations", json=body, headers=as_user(uid))
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def send_files(
    client: httpx.AsyncClient, chat_id: str, *uploads: dict[str, Any], uid: str = "alice"
) -> None:
    response = await client.post(
        f"/api/conversations/{chat_id}/messages",
        json={"content": "see", "attachment_ids": [upload["id"] for upload in uploads]},
        headers=as_user(uid),
    )
    assert response.status_code == 201, response.text


async def upload_pdf(client: httpx.AsyncClient, pages: int, uid: str = "alice") -> dict[str, Any]:
    response = await client.post(
        "/api/attachments",
        files={"file": ("d.pdf", simple_pdf(pages), "application/pdf")},
        data={"endpoint_id": "ep-1", "model": "test-model"},
        headers=as_user(uid) | UPLOAD_HEADERS,
    )
    assert response.status_code == 201, response.text
    return response.json()


def stored_bytes(app: FastAPI) -> int:
    """Every byte the attachment files and the project blobs hold, walked."""
    data_dir = app.state.settings.data_dir
    total = 0
    for root in (data_dir / "attachments", data_dir / filestore.STORE_DIR / "blobs"):
        for directory, _, names in os.walk(root):
            total += sum(os.lstat(os.path.join(directory, name)).st_size for name in names)
    return total


async def disk_figures(client: httpx.AsyncClient) -> dict[str, Any]:
    response = await client.get("/api/admin/disk", headers=as_admin())
    assert response.status_code == 200, response.text
    return response.json()


# --- each person's space ----------------------------------------------------------


async def test_each_persons_space_by_mode_is_what_their_files_hold(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app, vision=True)
    data_dir = app.state.settings.data_dir
    simple = await new_chat(client)
    note = await upload_attachment(client, b"simple notes", filename="n.txt")
    pdf = await upload_pdf(client, 2)
    await send_files(client, simple, note, pdf)
    await upload_attachment(client, b"not sent yet", filename="u.txt")
    project = await new_project(client)
    for name in ("a.txt", "copy of a.txt"):
        assert (await put_file(client, project, b"shared bytes", name)).status_code == 201
    assert (await put_file(client, project, b"only once", "b.txt")).status_code == 201
    in_project = await new_chat(client, project)
    attached = await upload_attachment(client, b"in a project chat", filename="p.txt")
    await send_files(client, in_project, attached)
    bobs = await new_project(client, uid="bob")
    assert (await put_file(client, bobs, b"shared bytes", "a.txt", uid="bob")).status_code == 201
    await new_chat(client, uid="carol")
    await client.get("/api/me", headers=as_user("dave"))

    # From the files themselves: each attachment file under the column its
    # chat decides (unsent: Simple), each blob file under its owner's.
    expected = {uid: [0, 0] for uid in ("alice", "bob", "carol")}
    rows = await query(
        app,
        "SELECT a.user_uid, a.stored_path, c.project_id FROM attachments a"
        " LEFT JOIN messages m ON m.id = a.message_id"
        " LEFT JOIN conversations c ON c.id = m.conversation_id",
    )
    for uid, stored_path, project_id in rows:
        expected[uid][project_id is not None] += (data_dir / stored_path).stat().st_size
    for uid, blob_id in await query(app, "SELECT owner_uid, id FROM file_blobs"):
        expected[uid][1] += filestore.blob_path(data_dir, blob_id).stat().st_size
    body = await disk_figures(client)
    assert {p["uid"]: [p["simple_bytes"], p["project_bytes"]] for p in body["users"]} == expected
    # The PDF's document and both its pages are Simple bytes; so is the unsent upload.
    pages = await query(app, "SELECT COUNT(*) FROM attachments WHERE source_id = ?", pdf["id"])
    assert pages == [(2,)]
    pdf_bytes = sum(
        size
        for (size,) in await query(
            app, "SELECT size FROM attachments WHERE id = ? OR source_id = ?", pdf["id"], pdf["id"]
        )
    )
    assert expected["alice"][0] == len(b"simple notes") + pdf_bytes + len(b"not sent yet")
    # Identical bytes once for alice, and again for bob, whose blob is his own.
    assert expected["alice"][1] == len(b"shared bytes") + len(b"only once") + len(
        b"in a project chat"
    )
    assert expected["bob"] == [0, len(b"shared bytes")]
    assert expected["carol"] == [0, 0]
    # Every stored byte lands in exactly one column.
    assert sum(sum(pair) for pair in expected.values()) == stored_bytes(app)
    assert body["total"] == {
        "simple_bytes": sum(pair[0] for pair in expected.values()),
        "project_bytes": sum(pair[1] for pair in expected.values()),
    }
    assert [p["uid"] for p in body["users"]] == ["alice", "bob", "carol"]
    # dave and the admin hold nothing: counted, never listed.
    assert body["others"] == 2


async def test_people_are_sorted_by_total_then_username_then_uid(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    await upload_attachment(client, b"a few bytes", uid="u4")
    for uid, username in (("u3", "sam"), ("u1", "sam"), ("u2", "aaron"), ("u4", "zed")):
        response = await client.post(
            "/api/conversations",
            json={"endpoint_id": "ep-1", "model": "test-model"},
            headers=as_user(uid, username),
        )
        assert response.status_code == 201
    users = (await disk_figures(client))["users"]
    assert [(p["uid"], p["username"]) for p in users] == [
        ("u4", "zed"),
        ("u2", "aaron"),
        ("u1", "sam"),
        ("u3", "sam"),
    ]


async def test_a_person_holding_only_a_project_or_only_an_upload_is_listed(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    await new_project(client, uid="pam")
    await upload_attachment(client, b"unsent", uid="uma")
    await client.get("/api/me", headers=as_user("nora"))
    body = await disk_figures(client)
    assert {p["uid"]: (p["simple_bytes"], p["project_bytes"]) for p in body["users"]} == {
        "uma": (len(b"unsent"), 0),
        "pam": (0, 0),
    }
    assert body["others"] == 2  # nora and the admin


# --- the app's figures and the shapes ---------------------------------------------


class DiskUsage(NamedTuple):
    total: int
    used: int
    free: int


async def test_the_wire_shape_and_the_app_figures(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    janitor = app.state.store_janitor
    await wait_until(lambda: janitor["swept_at"] is not None)
    await seed_model(app)
    await new_chat(client)
    # A connection held open keeps the write-ahead log from being folded
    # back into the database when the request's own connection closes.
    held = await connect(db_path(app.state.settings.data_dir))
    try:
        body = await disk_figures(client)
        database = db_path(app.state.settings.data_dir)
        wal = database.with_name(database.name + "-wal")
        database_bytes = database.stat().st_size + wal.stat().st_size
    finally:
        await held.close()
    assert set(body) == {"users", "total", "others", "app"}
    assert all(set(person) == USER_KEYS for person in body["users"])
    assert set(body["total"]) == {"simple_bytes", "project_bytes"}
    assert set(body["app"]) == APP_KEYS
    assert body["app"] == {
        "data_free_bytes": AMPLE_FREE_BYTES,
        "min_free_bytes": 4096 * MIB,
        "low_disk": False,
        "cache_bytes": 0,
        "copies_bytes": 0,
        "cache_measured_at": janitor["cache_measured_at"],
        "database_bytes": database_bytes,
        "janitor_brake": False,
        "strays": None,
    }
    assert janitor["cache_measured_at"] is not None
    # Below the floor uploads stop, and the page says so the way the limits page does.
    monkeypatch.setattr(shutil, "disk_usage", lambda path: DiskUsage(0, 0, 4096 * MIB - 1))
    figures = (await disk_figures(client))["app"]
    assert (figures["data_free_bytes"], figures["low_disk"]) == (4096 * MIB - 1, True)
    settings = (await client.get("/api/admin/settings", headers=as_admin())).json()
    assert settings["storage"]["low_disk"] is True
    # The janitor's pause and what it holds back, from its last sweep.
    janitor.update(
        brake=True,
        strays={"files": 21, "bytes": 84, "all_files": 70},
        cache_bytes=777,
        copies_bytes=555,
        cache_measured_at="2026-09-27T10:00:00.000000+00:00",
    )
    figures = (await disk_figures(client))["app"]
    assert figures["janitor_brake"] is True
    assert figures["strays"] == {"files": 21, "bytes": 84, "all_files": 70}
    assert (figures["cache_bytes"], figures["copies_bytes"], figures["cache_measured_at"]) == (
        777,
        555,
        "2026-09-27T10:00:00.000000+00:00",
    )


async def test_the_copies_figure_is_null_until_the_copies_are_measured(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The preview cache measured is not the copies measured: after a
    restart, or while their sweep fails, the copies' figure is null."""
    data_dir = app.state.settings.data_dir
    janitor = app.state.store_janitor
    await wait_until(lambda: janitor["swept_at"] is not None)
    plant_copy(data_dir, filestore.new_id(), "image-2048.png", 50)
    janitor.update(attachments.janitor_state())
    assert (await disk_figures(client))["app"]["copies_bytes"] is None
    real = copies.sweep

    async def failing(*args: Any) -> Any:
        raise PermissionError("unreadable")

    monkeypatch.setattr(copies, "sweep", failing)
    with pytest.raises(PermissionError):
        await attachments._sweep_once(data_dir, attachments.ORPHAN_TTL_S, frozenset(), janitor)
    figures = (await disk_figures(client))["app"]
    assert figures["cache_measured_at"] is not None and figures["copies_bytes"] is None
    monkeypatch.setattr(copies, "sweep", real)
    await attachments._sweep_once(data_dir, attachments.ORPHAN_TTL_S, frozenset(), janitor)
    assert (await disk_figures(client))["app"]["copies_bytes"] == 50


def test_the_database_figure_counts_a_missing_wal_as_nothing(tmp_path: Path) -> None:
    database = db_path(tmp_path)
    database.write_bytes(b"x" * 4096)
    assert disk.database_bytes(tmp_path) == 4096
    database.with_name(database.name + "-wal").write_bytes(b"w" * 100)
    assert disk.database_bytes(tmp_path) == 4196


async def test_only_sizes_leave_the_server(app: FastAPI, client: httpx.AsyncClient) -> None:
    """Titles, file names, project names and ids of anything a person holds
    never appear — in the figures or in a preview."""
    await seed_model(app)
    chat = await new_chat(client, title="Parsnip plans")
    upload = await upload_attachment(client, b"secret", filename="turnip-ledger.txt")
    await send_files(client, chat, upload)
    project = await new_project(client, name="Beetroot vault")
    assert (await put_file(client, project, b"x", "radish-notes.txt")).status_code == 201
    await execute(app, "UPDATE conversations SET updated_at = ?", OLD)
    texts = [json.dumps(await disk_figures(client))]
    for mode in ("simple", "project"):
        response = await client.post(
            "/api/admin/disk/cleanup/preview",
            json={"mode": mode, "uids": ["alice"], "days": 1},
            headers=as_admin(),
        )
        assert response.status_code == 200
        texts.append(response.text)
    blobs = [row[0] for row in await query(app, "SELECT id FROM file_blobs")]
    ids = [chat, upload["id"], project, *blobs]
    for text in texts:
        for secret in ("Parsnip", "turnip", "Beetroot", "radish", *ids):
            assert secret not in text


# --- admin only, strict bodies ------------------------------------------------------

PREVIEW = {"mode": "simple", "uids": ["alice"], "days": 90}
CLEANUP = {"mode": "simple", "uids": ["alice"], "cutoff": OLD, "count": 0}
ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "/api/admin/disk", None),
    ("POST", "/api/admin/disk/cleanup/preview", PREVIEW),
    ("POST", "/api/admin/disk/cleanup", CLEANUP),
    ("POST", "/api/admin/disk/janitor", {}),
    ("POST", "/api/admin/disk/cache/clear", {}),
    ("GET", "/api/admin/disk/strays", None),
    ("POST", "/api/admin/disk/strays/delete", {"files": 0, "bytes": 0}),
]


async def test_every_disk_route_is_admin_only(app: FastAPI, client: httpx.AsyncClient) -> None:
    from test_modes import MODE_INDEPENDENT

    assert {(method, path) for method, path, _ in ROUTES} <= MODE_INDEPENDENT
    for method, path, body in ROUTES:
        response = await client.request(method, path, json=body, headers=as_user("alice"))
        assert (response.status_code, response.json()) == (403, {"detail": "admin only"}), path
        anonymous = await client.request(method, path, json=body)
        assert anonymous.status_code == 401, path
    # The control: an admin gets through (a cleanup with nothing to do included).
    for method, path, body in ROUTES:
        response = await client.request(method, path, json=body, headers=as_admin())
        assert response.status_code < 400 or response.json()["detail"]["error"] == "not_paused", (
            path,
            response.text,
        )


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/admin/disk/cleanup/preview", PREVIEW | {"extra": 1}),
        ("/api/admin/disk/cleanup/preview", PREVIEW | {"mode": "rpg"}),
        ("/api/admin/disk/cleanup/preview", PREVIEW | {"uids": []}),
        ("/api/admin/disk/cleanup/preview", PREVIEW | {"uids": [f"u{n}" for n in range(501)]}),
        ("/api/admin/disk/cleanup/preview", PREVIEW | {"uids": [1]}),
        ("/api/admin/disk/cleanup/preview", PREVIEW | {"days": 0}),
        ("/api/admin/disk/cleanup/preview", PREVIEW | {"days": 3651}),
        ("/api/admin/disk/cleanup/preview", PREVIEW | {"days": True}),
        ("/api/admin/disk/cleanup/preview", PREVIEW | {"days": "90"}),
        ("/api/admin/disk/cleanup", CLEANUP | {"extra": 1}),
        ("/api/admin/disk/cleanup", CLEANUP | {"count": -1}),
        ("/api/admin/disk/cleanup", CLEANUP | {"cutoff": "2026-06-01T12:00:00"}),
        ("/api/admin/disk/cleanup", CLEANUP | {"cutoff": "2026-06-01"}),
        ("/api/admin/disk/cleanup", CLEANUP | {"cutoff": "last spring"}),
        ("/api/admin/disk/cleanup", CLEANUP | {"cutoff": 1780000000}),
        ("/api/admin/disk/cleanup", CLEANUP | {"cutoff": "0001-01-01T00:00:00+05:00"}),
        ("/api/admin/disk/strays/delete", {"files": 0, "bytes": 0, "extra": 1}),
        ("/api/admin/disk/strays/delete", {"files": -1, "bytes": 0}),
        ("/api/admin/disk/strays/delete", {"files": 0}),
    ],
)
async def test_bodies_are_strict(client: httpx.AsyncClient, path: str, body: Any) -> None:
    response = await client.post(path, json=body, headers=as_admin())
    assert response.status_code == 422, response.text


async def test_five_hundred_people_after_deduplication_are_accepted(
    client: httpx.AsyncClient,
) -> None:
    uids = [f"u{n}" for n in range(500)] * 2
    response = await client.post(
        "/api/admin/disk/cleanup/preview", json=PREVIEW | {"uids": uids}, headers=as_admin()
    )
    assert response.status_code == 200, response.text
    assert response.json()["count"] == 0
