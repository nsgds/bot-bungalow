"""Project Mode's switch: the admin routes and ``/api/me``'s modes, a fresh
install starting off, an unreadable row reading as off, and the switch
rewriting nothing; the default-deny classification of every route the app
serves (each in exactly one class, each class's rule exercised route by
route); and work already running when the switch goes off."""

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator, Callable, Iterable
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from conftest import (
    app_with,
    as_admin,
    as_user,
    make_settings,
    png_bytes,
    seed_model,
    set_project_mode,
    upload_attachment,
)
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from feed_fixtures import first_response
from mail_fixtures import app_db, send_note
from pdf_fixtures import simple_pdf
from test_attachments import insert_byteless, wait_until
from test_files_janitor import HOUR, plant_part
from test_files_upload import STREAM, execute, new_project, put_file, query
from test_streaming_routes import send, sse_events

from bungalow.db import db_path, run_migrations
from bungalow.main import create_app
from bungalow.streamhub import hub

OFF = {"detail": {"error": "project_mode_off", "message": "Project Mode is turned off."}}
JSON = {"Content-Type": "application/json"}

Route = tuple[str, str]
Ids = dict[str, str]


def assert_off(response: httpx.Response, route: object = None) -> None:
    assert (response.status_code, response.json()) == (403, OFF), (route, response.text)


async def switch(
    client: httpx.AsyncClient, on: bool, admin: dict[str, str] | None = None
) -> None:
    response = await client.put(
        "/api/admin/modes", json={"project": on}, headers=admin or as_admin()
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"project": on}


async def stored_mode(app: FastAPI) -> list[tuple[Any, ...]]:
    return await query(app, "SELECT value FROM app_settings WHERE key = 'project_mode'")


async def new_chat(
    client: httpx.AsyncClient, project_id: str | None = None, uid: str = "alice"
) -> str:
    body: dict[str, Any] = {"endpoint_id": "ep-1", "model": "test-model"}
    if project_id is not None:
        body["project_id"] = project_id
    response = await client.post("/api/conversations", json=body, headers=as_user(uid))
    assert response.status_code == 201, response.text
    return response.json()["id"]


# --- the switch --------------------------------------------------------------


async def test_a_fresh_install_starts_with_project_mode_off(
    tmp_path: Path, fake_openai: FakeOpenAI
) -> None:
    async with app_with(tmp_path, fake_openai, project_mode=None) as (app, client):
        assert await stored_mode(app) == []
        me = await client.get("/api/me", headers=as_user("alice"))
        assert me.json()["modes"] == {"project": False}
        admin = await client.get("/api/admin/modes", headers=as_admin())
        assert admin.json() == {"project": False}
        assert_off(await client.get("/api/projects", headers=as_user("alice")))
        assert_off(await client.get("/api/storage", headers=as_user("alice")))


async def test_an_admin_turns_project_mode_on_and_off(
    tmp_path: Path, fake_openai: FakeOpenAI, caplog: pytest.LogCaptureFixture
) -> None:
    async with app_with(tmp_path, fake_openai, project_mode=None) as (app, client):
        # A username unlike the uid, so the log line is seen to name the uid.
        root = as_admin("admin", "Root Person")
        with caplog.at_level(logging.INFO, logger="bungalow"):
            for on in (True, False, True):
                await switch(client, on, root)
                assert await stored_mode(app) == [("on" if on else "off",)]
                admin = await client.get("/api/admin/modes", headers=as_admin())
                assert admin.json() == {"project": on}
                me = await client.get("/api/me", headers=as_user("alice"))
                assert me.json()["modes"] == {"project": on}
                projects = await client.get("/api/projects", headers=as_user("alice"))
                assert projects.status_code == (200 if on else 403)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("admin modes")]
    assert lines == [
        "admin modes updated by admin: project=on",
        "admin modes updated by admin: project=off",
        "admin modes updated by admin: project=on",
    ]


async def test_only_an_admin_reads_or_flips_the_switch(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    for method, kwargs in (("GET", {}), ("PUT", {"json": {"project": False}})):
        response = await client.request(
            method, "/api/admin/modes", headers=as_user("alice"), **kwargs
        )
        assert (response.status_code, response.json()) == (403, {"detail": "admin only"})
    assert await stored_mode(app) == [("on",)]


@pytest.mark.parametrize(
    "body",
    [
        {"project": "false"},
        {"project": 0},
        {"project": None},
        {},
        {"project": False, "rpg": False},
    ],
)
async def test_the_switch_takes_one_strict_boolean_and_nothing_else(
    app: FastAPI, client: httpx.AsyncClient, body: dict[str, Any]
) -> None:
    response = await client.put("/api/admin/modes", json=body, headers=as_admin())
    assert response.status_code == 422, response.text
    assert await stored_mode(app) == [("on",)]


async def test_an_unreadable_value_reads_as_off_and_is_logged_once(
    app: FastAPI, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    value = f"yes-{uuid4().hex[:8]}"
    await execute(app, "UPDATE app_settings SET value = ? WHERE key = 'project_mode'", value)
    with caplog.at_level(logging.WARNING, logger="bungalow"):
        for _ in range(2):
            me = await client.get("/api/me", headers=as_user("alice"))
            assert me.json()["modes"] == {"project": False}
        admin = await client.get("/api/admin/modes", headers=as_admin())
        assert admin.json() == {"project": False}
        assert_off(await client.get("/api/projects", headers=as_user("alice")))
        await execute(app, "UPDATE app_settings SET value = 'off' WHERE key = 'project_mode'")
        assert_off(await client.get("/api/projects", headers=as_user("alice")))
    warnings = [r.getMessage() for r in caplog.records if "project_mode" in r.getMessage()]
    assert len(warnings) == 1 and value in warnings[0]


async def snapshot(app: FastAPI) -> dict[str, Any]:
    """Every row (but the switch's own and ``users.last_seen``, which any
    request moves) and every file under the data dir but the database's."""
    tables = await query(
        app, "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    )
    out: dict[str, Any] = {}
    for (table,) in tables:
        if table == "users":
            sql = "SELECT uid, username, is_seen_admin FROM users ORDER BY uid"
        elif table == "app_settings":
            sql = "SELECT * FROM app_settings WHERE key != 'project_mode' ORDER BY key"
        else:
            sql = f"SELECT * FROM {table} ORDER BY rowid"
        out[table] = await query(app, sql)
    data_dir: Path = app.state.settings.data_dir
    db_name = db_path(data_dir).name
    out["files"] = {
        str(path.relative_to(data_dir)): (
            hashlib.sha256(path.read_bytes()).hexdigest(),
            path.stat().st_mtime_ns,
        )
        for path in sorted(data_dir.rglob("*"))
        if path.is_file() and not path.name.startswith(db_name)
    }
    return out


async def test_turning_it_off_and_on_again_changes_no_row_and_no_file(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project_id = await new_project(client)
    upload = await put_file(client, project_id, b"version one", "notes.txt")
    file_id = upload.json()["entry"]["id"]
    await put_file(client, project_id, b"version two", "notes.txt", on_conflict="replace")
    chat = await new_chat(client, project_id)
    attachment = await upload_attachment(client, b"attached", filename="a.txt")
    sent = await send(client, chat, "hello", attachment_ids=[attachment["id"]])
    assert sent.status_code == 201, sent.text
    simple = await new_chat(client)
    await switch(client, True)  # the admin's own user row, before the snapshot
    before = await snapshot(app)
    assert before["project_entries"] and before["messages"] and len(before["files"]) >= 3

    await switch(client, False)
    alice = as_user("alice")
    assert_off(await client.delete(f"/api/projects/{project_id}", headers=alice | JSON))
    assert_off(await client.delete(f"/api/conversations/{chat}", headers=alice | JSON))
    assert_off(await send(client, chat, "while off"))
    assert_off(
        await client.delete(f"/api/projects/{project_id}/entries/{file_id}", headers=alice | JSON)
    )
    assert_off(await put_file(client, project_id, b"version three", "notes.txt"))
    await switch(client, True)

    assert await snapshot(app) == before
    listed = await client.get(f"/api/projects/{project_id}/conversations", headers=alice)
    assert [c["id"] for c in listed.json()] == [chat]
    assert (await client.get(f"/api/conversations/{simple}", headers=alice)).status_code == 200


# --- default-deny: every route in exactly one class ---------------------------

P = "/api/projects/{project_id}"
VAULT = "a passphrase for the vault"
V = P + "/files/{file_id}/versions"
E = P + "/entries"


def req(
    json: Any = None,
    params: dict[str, str] | None = None,
    upload: bytes | None = None,
    headers: dict[str, str] | None = None,
    stream: bool = False,
    **path: str,
) -> dict[str, Any]:
    return {
        "json": json,
        "params": params,
        "upload": upload,
        "headers": headers,
        "stream": stream,
        "path": path,
    }


# Refused while off, with the requester's own valid ids — the router-level
# dependency on routes/projects.py and routes/files.py. In the order the
# mode-on control can run them top to bottom: the destructive ones last.
PROJECT_SCOPED: dict[Route, Callable[[Ids], dict[str, Any]]] = {
    ("GET", "/api/storage"): lambda i: req(),
    ("GET", "/api/projects"): lambda i: req(),
    ("POST", "/api/projects"): lambda i: req(json={"name": "Orchard"}),
    ("GET", P): lambda i: req(),
    ("PUT", P): lambda i: req(json={"name": "Allotment"}),
    ("PUT", P + "/files-seen"): lambda i: req(json={}),
    ("POST", P + "/unlock"): lambda i: req(json={"password": VAULT}, project_id=i["vault"]),
    ("POST", P + "/lock"): lambda i: req(json={}, project_id=i["vault"]),
    ("PUT", P + "/password"): lambda i: req(
        json={"old": VAULT, "new": VAULT}, project_id=i["vault"]
    ),
    ("GET", P + "/conversations"): lambda i: req(),
    ("GET", "/api/projects/activity"): lambda i: req(),
    ("GET", "/api/projects/activity/stream"): lambda i: req(stream=True),
    ("GET", P + "/mail"): lambda i: req(params={"view": "recent"}),
    ("GET", "/api/mail/{mail_id}"): lambda i: req(mail_id=i["mail"]),
    ("POST", "/api/mail/{mail_id}/dismiss"): lambda i: req(json={}, mail_id=i["mail"]),
    ("POST", P + "/chains/{chain_id}/hide"): lambda i: req(json={}, chain_id=i["chain"]),
    ("POST", P + "/chains/{chain_id}/allow"): lambda i: req(json={}, chain_id=i["chain"]),
    ("POST", P + "/chains/{chain_id}/resume"): lambda i: req(json={}, chain_id=i["restarted"]),
    ("POST", P + "/automatic/stop"): lambda i: req(json={}),
    ("POST", P + "/automatic/resume"): lambda i: req(json={}),
    ("GET", P + "/delete-summary"): lambda i: req(),
    ("GET", P + "/folders"): lambda i: req(),
    ("POST", P + "/folders"): lambda i: req(json={"name": "Seeds"}),
    ("GET", P + "/folders/{folder}"): lambda i: req(folder=i["folder"]),
    ("POST", P + "/files"): lambda i: req(upload=b"sown"),
    # Only an encrypted project's chats upload here: a plain one is 409 (the control).
    ("POST", P + "/attachments"): lambda i: req(upload=b"sown"),
    ("POST", P + "/files/check"): lambda i: req(json={"files": [{"dir": "", "name": "x.txt"}]}),
    ("GET", P + "/files/recent"): lambda i: req(),
    ("GET", P + "/files/{file_id}"): lambda i: req(file_id=i["text"]),
    ("GET", V): lambda i: req(file_id=i["text"]),
    ("GET", V + "/delete-summary"): lambda i: req(
        file_id=i["text"], params={"older_than": i["text_v3"]}
    ),
    ("GET", V + "/{version_id}/text"): lambda i: req(file_id=i["text"], version_id=i["text_v3"]),
    ("GET", V + "/{version_id}/download"): lambda i: req(
        file_id=i["text"], version_id=i["text_v3"]
    ),
    ("GET", V + "/{version_id}/image"): lambda i: req(file_id=i["image"], version_id=i["image_v"]),
    ("GET", V + "/{version_id}/preview"): lambda i: req(
        file_id=i["page"], version_id=i["page_v"], headers={"Sec-Fetch-Dest": "iframe"}
    ),
    ("GET", V + "/{version_id}/pages"): lambda i: req(file_id=i["pdf"], version_id=i["pdf_v"]),
    ("GET", V + "/{version_id}/pages/{page}"): lambda i: req(
        file_id=i["pdf"], version_id=i["pdf_v"], page="1"
    ),
    ("PUT", P + "/files/{file_id}/text"): lambda i: req(
        json={"text": "edited\n", "base_version_id": i["text_v3"]}, file_id=i["text"]
    ),
    ("POST", V + "/{version_id}/restore"): lambda i: req(
        json={}, file_id=i["text"], version_id=i["text_v1"]
    ),
    ("POST", V + "/{version_id}/attach"): lambda i: req(
        json={"endpoint_id": "ep-1", "model": "test-model"},
        file_id=i["text"],
        version_id=i["text_v3"],
    ),
    ("GET", E + "/{entry_id}/delete-summary"): lambda i: req(entry_id=i["folder"]),
    ("PUT", E + "/{entry_id}"): lambda i: req(json={"name": "Docs"}, entry_id=i["folder"]),
    ("POST", E + "/delete-summary"): lambda i: req(json={"ids": [i["folder"]]}),
    ("POST", E + "/move"): lambda i: req(json={"ids": [i["text"]], "to": i["folder"]}),
    ("DELETE", V + "/{version_id}"): lambda i: req(file_id=i["text"], version_id=i["text_v1"]),
    ("DELETE", V): lambda i: req(file_id=i["text"], params={"older_than": i["text_v3"]}),
    ("POST", E + "/delete"): lambda i: req(json={"ids": [i["spare"]]}),
    ("DELETE", E + "/{entry_id}"): lambda i: req(entry_id=i["image"]),
    ("DELETE", P): lambda i: req(),
}

C = "/api/conversations/{conversation_id}"
# 403 for the requester's project chat while off; for a Simple chat (and a
# project chat while on) the status an empty chat normally answers, in this
# order; 404 for another user's project chat.
CONVERSATION_SCOPED: dict[Route, tuple[int, dict[str, Any]]] = {
    ("GET", C + "/meta"): (200, {}),
    ("GET", C): (200, {}),
    ("PUT", C): (200, {"json": {"title": "Renamed"}}),
    ("PUT", C + "/draft"): (200, {"json": {"draft": "half a thought"}}),
    ("GET", C + "/draft"): (200, {}),
    ("GET", C + "/availability"): (200, {}),
    ("GET", C + "/stream"): (404, {}),
    ("POST", C + "/cancel"): (409, {"json": {}}),
    ("GET", C + "/sends/{send_id}"): (200, {}),
    ("POST", C + "/undo"): (422, {"json": {}}),
    ("POST", C + "/regenerate"): (409, {"json": {"user_id": "none", "reply_id": "none"}}),
    ("POST", C + "/compact"): (422, {"json": {}}),
    ("POST", C + "/fork"): (
        404,
        {"json": {"at_message_id": "none", "endpoint_id": "ep-1", "model": "test-model"}},
    ),
    ("POST", C + "/messages"): (201, {"json": {"content": "hello"}}),
    ("GET", C + "/messages/{message_id}"): (404, {}),
    ("GET", C + "/file-changes"): (200, {}),
    ("GET", C + "/mail-summary"): (200, {}),
    ("PUT", C + "/seen"): (200, {"json": {}}),
    ("GET", C + "/proposals/{proposal_id}"): (404, {}),
    ("POST", C + "/proposals/{proposal_id}/apply"): (404, {"json": {}}),
    ("POST", C + "/turns/{turn_id}/proposals/apply"): (404, {"json": {}}),
    ("DELETE", C): (204, {}),
}

# Refused while off when it names a project_id, before the project lookup.
CONVERSATION_CREATE: frozenset[Route] = frozenset({("POST", "/api/conversations")})

# Refused while off for a row sent in a project chat and for any row with a
# version_id; any other row as always.
ATTACHMENT: frozenset[Route] = frozenset({("GET", "/api/attachments/{attachment_id}")})

SPA: Route = ("GET", "/{path:path}")
MODE_INDEPENDENT: frozenset[Route] = frozenset(
    {
        ("GET", "/api/me"),
        ("GET", "/api/models"),
        ("GET", "/api/conversations"),
        ("POST", "/api/attachments"),
        ("GET", "/api/prompts"),
        ("POST", "/api/prompts"),
        ("PUT", "/api/prompts/{prompt_id}"),
        ("DELETE", "/api/prompts/{prompt_id}"),
        ("GET", "/api/settings"),
        ("PUT", "/api/settings"),
        ("GET", "/api/admin/modes"),
        ("PUT", "/api/admin/modes"),
        # The disk page works in either mode: turning Project Mode off first
        # is how an admin stops new use before reclaiming space.
        ("GET", "/api/admin/disk"),
        ("POST", "/api/admin/disk/cleanup/preview"),
        ("POST", "/api/admin/disk/cleanup"),
        ("POST", "/api/admin/disk/janitor"),
        ("POST", "/api/admin/disk/cache/clear"),
        ("GET", "/api/admin/disk/strays"),
        ("POST", "/api/admin/disk/strays/delete"),
        ("GET", "/api/admin/settings"),
        ("PUT", "/api/admin/settings"),
        ("GET", "/api/admin/reasoning-presets"),
        ("GET", "/api/admin/prompts"),
        ("POST", "/api/admin/prompts"),
        ("PUT", "/api/admin/prompts/{prompt_id}"),
        ("DELETE", "/api/admin/prompts/{prompt_id}"),
        ("GET", "/api/admin/endpoints"),
        ("POST", "/api/admin/endpoints"),
        ("GET", "/api/admin/endpoints/{endpoint_id}"),
        ("PUT", "/api/admin/endpoints/{endpoint_id}"),
        ("DELETE", "/api/admin/endpoints/{endpoint_id}"),
        ("PUT", "/api/admin/endpoints/{endpoint_id}/models/{model:path}"),
        ("DELETE", "/api/admin/endpoints/{endpoint_id}/models/{model:path}"),
        ("GET", "/api/admin/endpoints/{endpoint_id}/models/{model:path}/wizard"),
        ("POST", "/api/admin/endpoints/{endpoint_id}/models/{model:path}/wizard"),
        ("GET", "/api/admin/endpoints/{endpoint_id}/models/{model:path}/measure-context"),
        ("POST", "/api/admin/endpoints/{endpoint_id}/models/{model:path}/measure-context"),
        (
            "POST",
            "/api/admin/endpoints/{endpoint_id}/models/{model:path}/measure-context/cancel",
        ),
        *(
            (method, path)
            for method in ("GET", "HEAD")
            for path in ("/openapi.json",)
        ),
        SPA,
    }
)

CLASSES: dict[str, Iterable[Route]] = {
    "project-scoped": PROJECT_SCOPED,
    "conversation-scoped": CONVERSATION_SCOPED,
    "conversation create": CONVERSATION_CREATE,
    "attachment": ATTACHMENT,
    "mode-independent": MODE_INDEPENDENT,
}

# The routes under /api/projects when this was written; the walk must find
# at least these, so the classification can never pass on an empty walk.
KNOWN_UNDER_PROJECTS = 30


def served_routes(app: FastAPI) -> set[Route]:
    """Every ``(method, path)`` the app serves, walked through the included
    routers: under this FastAPI ``app.routes`` holds none of the /api
    routes, only opaque included-router entries."""
    found: set[Route] = set()

    def walk(routes: Iterable[Any], prefix: str) -> None:
        for route in routes:
            router = getattr(route, "original_router", None)
            if router is not None:
                assert not router._low_priority_routes, "frontend routes the walk doesn't see"
                walk(router.routes, prefix + route.include_context.prefix)
                continue
            methods = getattr(route, "methods", None)
            assert methods, f"a route the walk can't classify: {route!r}"
            found.update((method, prefix + route.path) for method in methods)

    walk(app.routes, "")
    return found


def test_every_served_route_sits_in_exactly_one_class(app: FastAPI) -> None:
    served = served_routes(app)
    under_projects = {route for route in served if route[1].startswith("/api/projects")}
    assert len(under_projects) >= KNOWN_UNDER_PROJECTS
    assert under_projects | {("GET", "/api/storage")} <= set(PROJECT_SCOPED)
    # Shipped after the refusal was planned; the router-level dependency covers them.
    assert {
        ("POST", E + "/move"),
        ("POST", E + "/delete-summary"),
        ("POST", E + "/delete"),
        ("GET", V + "/delete-summary"),
        ("DELETE", V),
        ("GET", P + "/folders"),
        ("POST", V + "/{version_id}/attach"),
    } <= under_projects
    for route in sorted(served):
        homes = [name for name, members in CLASSES.items() if route in members]
        assert len(homes) == 1, f"{route} is in {homes or 'no class'}: classify it"
    listed: set[Route] = set().union(*(set(members) for members in CLASSES.values()))
    # The SPA route exists only when web/dist has been built.
    assert listed - served <= {SPA}, f"listed but not served: {sorted(listed - served)}"


async def project_ids(app: FastAPI, client: httpx.AsyncClient) -> Ids:
    """alice's project with two folders, a text file with three versions,
    an image, a PDF, a web page, two chats and a note waiting between them —
    built while the mode is on."""
    ids: Ids = {"project": await new_project(client)}
    db = await app_db(app)
    try:
        await db.execute(
            "INSERT INTO app_settings (key, value, updated_at)"
            " VALUES ('encrypted_projects', '{\"mode\": \"all\"}', 't')"
        )
        await db.commit()
    finally:
        await db.close()
    response = await client.post(
        "/api/projects",
        json={"name": "Vault", "encrypted": True, "password": VAULT},
        headers=as_user("alice"),
    )
    assert response.status_code == 201, response.text
    ids["vault"] = response.json()["id"]
    for key, name in (("folder", "Beds"), ("spare", "Spare")):
        response = await client.post(
            f"/api/projects/{ids['project']}/folders", json={"name": name}, headers=as_user("alice")
        )
        assert response.status_code == 201, response.text
        ids[key] = response.json()["id"]
    for n in (1, 2, 3):
        response = await put_file(
            client, ids["project"], f"version {n}".encode(), "notes.txt", on_conflict="replace"
        )
        assert response.status_code == 201, response.text
        ids["text"] = response.json()["entry"]["id"]
        ids[f"text_v{n}"] = response.json()["entry"]["latest"]["id"]
    for key, data, name in (
        ("image", png_bytes(), "pic.png"),
        ("pdf", simple_pdf(1), "d.pdf"),
        ("page", b"<p>seed list</p>", "list.html"),
    ):
        entry = (await put_file(client, ids["project"], data, name)).json()["entry"]
        ids[key], ids[f"{key}_v"] = entry["id"], entry["latest"]["id"]
    sender = await new_chat(client, ids["project"])
    recipient = await new_chat(client, ids["project"])
    db = await app_db(app)
    try:
        ids["mail"] = (await send_note(db, sender, recipient))[0].id
        # Two runs of automatic replies, paused at their limit and by a restart.
        for key, paused in (("chain", "budget"), ("restarted", "restart")):
            ids[key] = f"chain-{key}"
            await db.execute(
                "INSERT INTO mail_chains (id, project_id, owner_uid, first_words, created_at,"
                " paused) VALUES (?, ?, 'alice', 'plant beans', 't', ?)",
                (ids[key], ids["project"], paused),
            )
        await db.commit()
    finally:
        await db.close()
    return ids


async def project_call(
    client: httpx.AsyncClient, route: Route, ids: Ids, uid: str | None = "alice"
) -> httpx.Response:
    """``uid=None`` sends the same request with no identity."""
    method, template = route
    spec = PROJECT_SCOPED[route](ids)
    url = template.format(**{"project_id": ids["project"], **spec["path"]})
    if spec["upload"] is not None and template.endswith("/attachments"):
        headers = STREAM | {"X-Bungalow-Filename": "new.txt"}
        headers |= as_user(uid) if uid is not None else {}
        return await client.post(url, content=spec["upload"], headers=headers)
    if spec["upload"] is not None:
        if uid is None:
            return await client.post(
                url, content=spec["upload"], headers=STREAM | {"X-Bungalow-Filename": "new.txt"}
            )
        return await put_file(client, ids["project"], spec["upload"], "new.txt", uid=uid)
    headers = (as_user(uid) if uid is not None else {}) | (JSON if method != "GET" else {})
    headers |= spec["headers"] or {}
    if spec["stream"]:
        # A live stream never ends by itself: its start and first frame.
        return await first_response(client._transport.app, url, headers)  # type: ignore[attr-defined]
    return await client.request(
        method, url, json=spec["json"], params=spec["params"], headers=headers
    )


async def test_every_project_scoped_route_refuses_while_off(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    ids = await project_ids(app, client)
    await switch(client, False)
    for route in PROJECT_SCOPED:
        assert_off(await project_call(client, route, ids), route)
        # Identity still comes first: no header, no word about the mode.
        anonymous = await project_call(client, route, ids, uid=None)
        assert anonymous.status_code == 401, (route, anonymous.text)
    # The control: the same requests succeed once the mode is back.
    await switch(client, True)
    for route in PROJECT_SCOPED:
        response = await project_call(client, route, ids)
        if route == ("POST", P + "/attachments"):
            assert response.json()["detail"] == {"error": "use_plain_upload"}
            continue
        assert response.status_code < 400, (route, response.text)


async def conversation_call(
    client: httpx.AsyncClient, route: Route, conversation_id: str, uid: str = "alice"
) -> httpx.Response:
    method, template = route
    kwargs = CONVERSATION_SCOPED[route][1]
    headers = as_user(uid) | (JSON if method != "GET" else {})
    url = template.format(
        conversation_id=conversation_id,
        message_id="0", send_id="none" * 32,
        proposal_id="0" * 32,
        turn_id="0" * 32,
    )
    return await client.request(method, url, headers=headers, **kwargs)


async def test_every_conversation_route_refuses_a_project_chat_while_off(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    mine = await new_chat(client, await new_project(client))
    theirs = await new_chat(client, await new_project(client, uid="bob"), uid="bob")
    simple = await new_chat(client)
    await switch(client, False)
    for route, (normal, _) in CONVERSATION_SCOPED.items():
        assert_off(await conversation_call(client, route, mine), route)
        foreign = await conversation_call(client, route, theirs)
        assert (foreign.status_code, foreign.json()) == (
            404,
            {"detail": "conversation not found"},
        ), route
        plain = await conversation_call(client, route, simple)
        assert plain.status_code == normal, (route, plain.text)
        assert "conversation not found" not in plain.text, route
    await switch(client, True)
    for route, (normal, _) in CONVERSATION_SCOPED.items():
        response = await conversation_call(client, route, mine)
        assert response.status_code == normal, (route, response.text)


async def test_a_create_naming_a_project_is_refused_before_the_project_lookup(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    # This test exercises exactly this class: a new member must extend it.
    assert CONVERSATION_CREATE == {("POST", "/api/conversations")}
    await seed_model(app)
    project_id = await new_project(client)
    bobs = await new_project(client, uid="bob")
    await switch(client, False)
    for target in (project_id, bobs, "0" * 32):
        response = await client.post(
            "/api/conversations",
            json={"endpoint_id": "ep-1", "model": "test-model", "project_id": target},
            headers=as_user("alice"),
        )
        assert_off(response, target)
    numbers = await query(app, "SELECT next_chat_number FROM projects ORDER BY rowid")
    assert numbers == [(1,), (1,)]
    simple = await new_chat(client)
    meta = await client.get(f"/api/conversations/{simple}/meta", headers=as_user("alice"))
    assert meta.json()["project_id"] is None
    await switch(client, True)
    created = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model", "project_id": project_id},
        headers=as_user("alice"),
    )
    assert created.status_code == 201 and created.json()["project_number"] == 1
    foreign = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model", "project_id": bobs},
        headers=as_user("alice"),
    )
    assert foreign.status_code == 404


async def test_attachments_of_project_chats_and_project_files_refuse_while_off(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    # This test exercises exactly this class: a new member must extend it.
    assert ATTACHMENT == {("GET", "/api/attachments/{attachment_id}")}
    await seed_model(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    project_chat = await new_chat(client, project_id)
    in_project = await upload_attachment(client, b"in a project chat", filename="p.txt")
    assert (await send(client, project_chat, "see", attachment_ids=[in_project["id"]])).is_success
    simple_chat = await new_chat(client)
    in_simple = await upload_attachment(client, b"in a simple chat", filename="s.txt")
    assert (await send(client, simple_chat, "see", attachment_ids=[in_simple["id"]])).is_success
    (simple_message,) = await query(
        app, "SELECT id FROM messages WHERE conversation_id = ? AND role = 'user'", simple_chat
    )
    entry = (await put_file(client, project_id, b"project bytes", "f.txt")).json()["entry"]
    version_unsent = await insert_byteless(data_dir, entry["latest"]["id"])
    version_sent = await insert_byteless(
        data_dir, entry["latest"]["id"], message_id=simple_message[0]
    )
    bobs_chat = await new_chat(client, await new_project(client, uid="bob"), uid="bob")
    bobs = await upload_attachment(client, b"bob's", filename="b.txt", uid="bob")
    assert (await send(client, bobs_chat, "see", uid="bob", attachment_ids=[bobs["id"]])).is_success

    await switch(client, False)
    unsent = await upload_attachment(client, b"not sent yet", filename="u.txt")

    async def fetch(attachment_id: str) -> httpx.Response:
        return await client.get(f"/api/attachments/{attachment_id}", headers=as_user("alice"))

    for attachment_id in (in_project["id"], version_unsent, version_sent):
        assert_off(await fetch(attachment_id), attachment_id)
    for attachment_id, data in (
        (unsent["id"], b"not sent yet"),
        (in_simple["id"], b"in a simple chat"),
    ):
        response = await fetch(attachment_id)
        assert (response.status_code, response.content) == (200, data)
    foreign = await fetch(bobs["id"])
    assert (foreign.status_code, foreign.json()) == (404, {"detail": "attachment not found"})
    await switch(client, True)
    served = await fetch(in_project["id"])
    assert (served.status_code, served.content) == (200, b"in a project chat")
    # A version row is served from the version it references once the mode is back.
    served = await fetch(version_unsent)
    assert (served.status_code, served.content) == (200, b"project bytes")


async def test_mode_independent_reads_answer_while_off(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await switch(client, False)
    reads = [
        (path, headers)
        for method, path in sorted(MODE_INDEPENDENT)
        if method == "GET" and path.startswith("/api/") and "{" not in path
        for headers in ([as_admin()] if path.startswith("/api/admin/") else [as_user("alice")])
    ]
    assert len(reads) >= 8
    for path, headers in reads:
        response = await client.get(path, headers=headers)
        assert response.status_code == 200, (path, response.text)


# --- work already running when the switch goes off -----------------------------


async def test_a_reply_started_before_the_switch_goes_off_lands_and_is_saved(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    chat = await new_chat(client, await new_project(client))
    release = asyncio.Event()
    fake_openai.script_stream(["Hel", release, "lo"])
    sending = asyncio.create_task(send(client, chat, "hi", stream=True))

    def mid_stream() -> bool:
        generation = hub.get(chat)
        return generation is not None and len(generation.events) >= 1

    await wait_until(mid_stream)
    await switch(client, False)
    assert_off(await client.get(f"/api/conversations/{chat}", headers=as_user("alice")))
    release.set()
    response = await asyncio.wait_for(sending, 5)
    assert sse_events(response.text)[-1]["type"] == "done"
    rows = await query(
        app,
        "SELECT role, content FROM messages WHERE conversation_id = ? ORDER BY created_at, rowid",
        chat,
    )
    assert rows == [("user", "hi"), ("assistant", "Hello")]
    await switch(client, True)
    detail = await client.get(f"/api/conversations/{chat}", headers=as_user("alice"))
    assert [m["content"] for m in detail.json()["messages"]] == ["hi", "Hello"]


async def test_an_upload_mid_stream_when_the_switch_goes_off_still_finalizes(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    resume = asyncio.Event()
    halves = (b"first half, ", b"second half")

    async def body() -> AsyncIterator[bytes]:
        yield halves[0]
        await resume.wait()
        yield halves[1]

    uploading = asyncio.create_task(
        put_file(client, project_id, body(), "late.txt", length=sum(map(len, halves)))
    )
    await wait_until(lambda: "alice" in app.state.store_uploads)
    await switch(client, False)
    resume.set()
    response = await asyncio.wait_for(uploading, 5)
    assert response.status_code == 201, response.text
    rows = await query(
        app,
        "SELECT e.name, b.size FROM project_entries e"
        " JOIN project_file_versions v ON v.entry_id = e.id JOIN file_blobs b ON b.id = v.blob_id"
        " WHERE e.project_id = ?",
        project_id,
    )
    assert rows == [("late.txt", sum(map(len, halves)))]
    assert_off(
        await client.get(f"/api/projects/{project_id}/folders/root", headers=as_user("alice"))
    )
    await switch(client, True)
    listing = await client.get(f"/api/projects/{project_id}/folders/root", headers=as_user("alice"))
    assert [e["name"] for e in listing.json()["entries"]] == ["late.txt"]


async def test_the_janitor_sweeps_while_project_mode_is_off(
    tmp_path: Path, fake_openai: FakeOpenAI
) -> None:
    settings = make_settings(tmp_path / "data")
    await run_migrations(db_path(settings.data_dir))
    application = create_app(settings, transport=fake_openai.transport)
    await set_project_mode(application, False)
    stale = plant_part(settings.data_dir, 2 * HOUR)
    async with application.router.lifespan_context(application):
        await wait_until(lambda: application.state.store_janitor["swept_at"] is not None)
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            me = await client.get("/api/me", headers=as_user("alice"))
        assert me.json()["modes"] == {"project": False}
    assert not stale.exists()
