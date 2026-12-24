"""A locked encrypted project breaks nothing that is not about it (C-2), and
every route about it answers 423 or works without the key — never a 500,
never its text. The routes come from test_modes' classes, which every served
route must join: a new route is exercised here without listing it again."""

import httpx
import pytest
from conftest import as_admin, as_user, seed_model
from fastapi import FastAPI
from test_encrypted_projects import PASSWORD, allow, https_client
from test_modes import (
    CONVERSATION_SCOPED,
    PROJECT_SCOPED,
    VAULT,
    conversation_call,
    project_call,
    project_ids,
    served_routes,
)

from bungalow import crypto, encryption

SECRET = "a secret canary — ünï"
# Stored plain (migration 032): shown while locked, never to an admin.
VAULT_NAME = "the vault's name — ünï"
VAULT_ROUTES = {
    route for route in PROJECT_SCOPED if route[1].endswith(("/unlock", "/lock", "/password"))
}
GLOBAL_GETS = [
    "/api/me",
    "/api/models",
    "/api/conversations",
    "/api/prompts",
    "/api/settings",
    "/api/projects",
    "/api/storage",
]
ADMIN_GETS = ["/api/admin/disk", "/api/admin/disk/strays", "/api/admin/settings"]


@pytest.fixture(autouse=True)
def fast_kdf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        crypto.KdfParams, "fresh", classmethod(lambda cls: cls(8, 1, 1, b"\x05" * 16))
    )
    encryption._failures.clear()


async def locked_vault(app: FastAPI) -> tuple[str, str]:
    """alice's encrypted project, VAULT_NAME, with a chat holding SECRET in
    every sealed column a send writes; locked again afterwards."""
    async with await https_client(app) as web:
        response = await web.post(
            "/api/projects",
            json={"name": VAULT_NAME, "encrypted": True, "password": PASSWORD},
            headers=as_user("alice"),
        )
        assert response.status_code == 201, response.text
        pid = response.json()["id"]
        chat = await web.post(
            "/api/conversations",
            json={"endpoint_id": "ep-1", "model": "test-model", "project_id": pid, "title": SECRET},
            headers=as_user("alice"),
        )
        chat_id = chat.json()["id"]
        sent = await web.post(
            f"/api/conversations/{chat_id}/messages",
            json={"content": SECRET},
            headers=as_user("alice"),
        )
        assert sent.status_code == 201, sent.text
        await web.put(
            f"/api/conversations/{chat_id}/draft", json={"draft": SECRET}, headers=as_user("alice")
        )
        locked = await web.post(
            f"/api/projects/{pid}/lock",
            headers={**as_user("alice"), "Content-Type": "application/json"},
        )
        assert locked.status_code == 204
    return pid, chat_id


async def test_everything_else_works_beside_a_locked_vault(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    ids = await project_ids(app, client)
    await allow(app, everyone=True)
    await locked_vault(app)
    plain = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model", "project_id": ids["project"]},
        headers=as_user("alice"),
    )
    assert plain.status_code == 201, plain.text
    for route, (normal, _) in CONVERSATION_SCOPED.items():
        response = await conversation_call(client, route, plain.json()["id"])
        assert response.status_code == normal, (route, response.text)
    for route in PROJECT_SCOPED:
        if route in VAULT_ROUTES:
            continue
        response = await project_call(client, route, ids)
        if route == ("POST", "/api/projects/{project_id}/attachments"):
            assert response.json()["detail"] == {"error": "use_plain_upload"}
        else:
            assert response.status_code < 400, (route, response.text)
        assert SECRET not in response.text, route
    for path in GLOBAL_GETS:
        response = await client.get(path, headers=as_user("alice"))
        assert response.status_code == 200, (path, response.text)
        assert SECRET not in response.text, path
    admin_gets = sorted(
        path
        for method, path in served_routes(app)
        if method == "GET" and path.startswith("/api/admin") and "{" not in path
    )
    assert set(ADMIN_GETS) <= set(admin_gets)
    for path in admin_gets:
        response = await client.get(path, headers=as_admin())
        assert response.status_code == 200, (path, response.text)
        assert SECRET not in response.text, path
        assert VAULT_NAME not in response.text, path
    for path in ("/api/admin/disk/cleanup/preview", "/api/admin/disk/janitor"):
        response = await client.post(
            path, json={}, headers={**as_admin(), "Content-Type": "application/json"}
        )
        assert response.status_code < 500, (path, response.text)
        assert SECRET not in response.text, path
        assert VAULT_NAME not in response.text, path


async def test_every_route_about_a_locked_vault_is_423_or_keyless(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    await allow(app, everyone=True)
    pid, chat = await locked_vault(app)
    answered: dict[str, int] = {}
    for route, (normal, _) in CONVERSATION_SCOPED.items():
        if route[0] == "DELETE":
            continue
        response = await conversation_call(client, route, chat)
        assert response.status_code in (423, normal, 409), (route, response.text)
        assert response.status_code != 500, route
        assert SECRET not in response.text, route
        answered[f"{route[0]} {route[1]}"] = response.status_code
    assert answered["GET /api/conversations/{conversation_id}"] == 423
    listed = await client.get("/api/projects", headers=as_user("alice"))
    vault = next(p for p in listed.json() if p["id"] == pid)
    assert vault["locked"] is True and vault["name"] == VAULT_NAME
    for route in VAULT_ROUTES:
        response = await project_call(client, route, {"project": pid, "vault": pid})
        assert response.status_code in (403, 200, 204), (route, response.text)
    assert VAULT != PASSWORD


# Routes a locked project still answers: unlocking it, its locked shape, and
# getting rid of it. Every other route about it is 423, rows or none.
KEYLESS_PROJECT = VAULT_ROUTES | {
    ("GET", "/api/projects/{project_id}"),
    ("DELETE", "/api/projects/{project_id}"),
    ("GET", "/api/projects/{project_id}/delete-summary"),
}
KEYLESS_CHAT = {
    ("DELETE", "/api/conversations/{conversation_id}"),
    ("POST", "/api/conversations/{conversation_id}/cancel"),
    ("GET", "/api/conversations/{conversation_id}/sends/{send_id}"),  # a state word only
}


async def empty_locked_vault(app: FastAPI) -> tuple[str, str]:
    async with await https_client(app) as web:
        response = await web.post(
            "/api/projects",
            json={"name": "empty", "encrypted": True, "password": PASSWORD},
            headers=as_user("alice"),
        )
        pid = response.json()["id"]
        chat = await web.post(
            "/api/conversations",
            json={"endpoint_id": "ep-1", "model": "test-model", "project_id": pid},
            headers=as_user("alice"),
        )
        locked = await web.post(
            f"/api/projects/{pid}/lock",
            headers={**as_user("alice"), "Content-Type": "application/json"},
        )
        assert locked.status_code == 204
    return pid, chat.json()["id"]


@pytest.mark.parametrize("filled", [True, False])
async def test_locked_is_423_on_every_content_route(
    app: FastAPI, client: httpx.AsyncClient, filled: bool
) -> None:
    await seed_model(app)
    ids = await project_ids(app, client)
    await allow(app, everyone=True)
    pid, chat = await (locked_vault(app) if filled else empty_locked_vault(app))
    ids = {**ids, "project": pid}
    wrong: list[tuple[tuple[str, str], int]] = []
    for route in PROJECT_SCOPED:
        if route in KEYLESS_PROJECT or "{project_id}" not in route[1]:
            continue
        response = await project_call(client, route, ids)
        if response.status_code != 423:
            wrong.append((route, response.status_code))
    for route in CONVERSATION_SCOPED:
        if route in KEYLESS_CHAT:
            continue
        response = await conversation_call(client, route, chat)
        if response.status_code != 423:
            wrong.append((route, response.status_code))
    assert wrong == [], "\n".join(map(str, wrong))
