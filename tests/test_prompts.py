"""Prompt library, the user surface: CRUD on own customs, presets
read-only (seeded directly — the admin preset routes are test_admin.py's),
the name/body bounds, and the non-negotiable isolation suite — another
user's custom is 404 on PUT/DELETE and absent from every list, and an admin
identity gets no path into anyone's customs on this surface either."""

from pathlib import Path
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import as_admin, as_user, seed_prompt
from fastapi import FastAPI

from bungalow import db
from bungalow.routes.prompts import BODY_MAX_CHARS, NAME_MAX_CHARS, PROMPTS_PER_OWNER_MAX

# The CSRF middleware requires this on every mutating request, bodyless
# DELETEs included; httpx sets it by itself only when a json= body is present.
JSON = {"Content-Type": "application/json"}


async def create_prompt(
    client: httpx.AsyncClient, name: str = "Helper", body: str = "Be helpful.", uid: str = "alice"
) -> dict[str, Any]:
    response = await client.post(
        "/api/prompts", json={"name": name, "body": body}, headers=as_user(uid)
    )
    assert response.status_code == 201, response.text
    return response.json()


async def library(client: httpx.AsyncClient, uid: str = "alice") -> dict[str, Any]:
    response = await client.get("/api/prompts", headers=as_user(uid))
    assert response.status_code == 200
    return response.json()


# --- own customs -------------------------------------------------------------


async def test_library_starts_empty(client: httpx.AsyncClient) -> None:
    assert await library(client) == {"presets": [], "mine": []}


async def test_create_update_delete_own_custom(client: httpx.AsyncClient) -> None:
    created = await create_prompt(client, name="Helper", body="Be helpful.")
    assert set(created) == {"id", "name", "body", "shared", "updated_at"}
    assert (created["name"], created["body"], created["shared"]) == ("Helper", "Be helpful.", False)
    assert (await library(client))["mine"] == [created]

    response = await client.put(
        f"/api/prompts/{created['id']}",
        json={"name": "Helper v2", "body": "Be very helpful."},
        headers=as_user("alice"),
    )
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["id"] == created["id"]
    assert (updated["name"], updated["body"], updated["shared"]) == (
        "Helper v2",
        "Be very helpful.",
        False,
    )
    assert updated["updated_at"] >= created["updated_at"]
    assert (await library(client))["mine"] == [updated]

    response = await client.delete(f"/api/prompts/{created['id']}", headers=as_user("alice") | JSON)
    assert response.status_code == 204
    assert (await library(client))["mine"] == []
    # Gone is gone: the same id answers like any foreign one.
    response = await client.delete(f"/api/prompts/{created['id']}", headers=as_user("alice") | JSON)
    assert response.status_code == 404
    response = await client.put(
        f"/api/prompts/{created['id']}",
        json={"name": "x", "body": "y"},
        headers=as_user("alice"),
    )
    assert response.status_code == 404


async def test_name_is_stripped_and_bounds_are_422(client: httpx.AsyncClient) -> None:
    created = await create_prompt(client, name="  Padded  ", body="  two\nlines \n")
    assert created["name"] == "Padded"
    assert created["body"] == "  two\nlines \n"  # verbatim: what is shown is what is sent

    edge = await create_prompt(client, name="n" * NAME_MAX_CHARS, body="b" * BODY_MAX_CHARS)
    assert len(edge["name"]) == NAME_MAX_CHARS and len(edge["body"]) == BODY_MAX_CHARS

    rejected = [
        {"name": "", "body": "ok"},
        {"name": "   ", "body": "ok"},
        {"name": "n" * (NAME_MAX_CHARS + 1), "body": "ok"},
        {"name": "ok", "body": ""},
        {"name": "ok", "body": "b" * (BODY_MAX_CHARS + 1)},
        {"name": "ok"},
        {"body": "ok"},
        {"name": None, "body": "ok"},
    ]
    for body in rejected:
        response = await client.post("/api/prompts", json=body, headers=as_user("alice"))
        assert response.status_code == 422, body
        response = await client.put(
            f"/api/prompts/{created['id']}", json=body, headers=as_user("alice")
        )
        assert response.status_code == 422, body
    mine = (await library(client))["mine"]
    assert len(mine) == 2
    assert next(p for p in mine if p["id"] == created["id"]) == created  # a 422 PUT changed nothing


async def test_lists_sort_by_name(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    for name in ("banana", "Cherry", "apple"):
        await create_prompt(client, name=name)
    await seed_prompt(app, name="zeta", body="z")
    await seed_prompt(app, name="Alpha", body="a")
    result = await library(client)
    # Default collation, the same ORDER BY as the admin preset list.
    assert [p["name"] for p in result["mine"]] == ["Cherry", "apple", "banana"]
    assert [p["name"] for p in result["presets"]] == ["Alpha", "zeta"]
    assert all(p["shared"] for p in result["presets"])


# --- isolation ---------------------------------------------------------------


async def test_another_users_custom_is_404_and_invisible(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    alices = await create_prompt(client, uid="alice")
    bobs_id = await seed_prompt(app, name="Bob's", body="mine", owner_uid="bob")

    bob = as_user("bob")
    response = await client.put(
        f"/api/prompts/{alices['id']}", json={"name": "taken", "body": "over"}, headers=bob
    )
    assert response.status_code == 404  # never 403, never 2xx
    response = await client.delete(f"/api/prompts/{alices['id']}", headers=bob | JSON)
    assert response.status_code == 404

    # Each list holds exactly the requester's rows, and nothing leaks either way.
    assert [p["id"] for p in (await library(client, "bob"))["mine"]] == [bobs_id]
    assert (await library(client, "bob"))["presets"] == []
    assert (await library(client, "alice"))["mine"] == [alices]
    assert (await library(client, "carol")) == {"presets": [], "mine": []}


async def test_admin_identity_has_no_path_into_customs(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Admin group membership changes nothing on this surface: an admin's
    library is their own, and a foreign custom is the same 404."""
    alices = await create_prompt(client, uid="alice")
    root = as_admin("root")
    edit = {"name": "taken", "body": "over"}
    response = await client.put(f"/api/prompts/{alices['id']}", json=edit, headers=root)
    assert response.status_code == 404
    response = await client.delete(f"/api/prompts/{alices['id']}", headers=root | JSON)
    assert response.status_code == 404
    assert (await library(client, "root"))["mine"] == []
    assert (await library(client, "alice"))["mine"] == [alices]  # untouched


# --- presets -----------------------------------------------------------------


async def test_presets_are_visible_to_everyone_and_read_only(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    preset_id = await seed_prompt(app, name="House style", body="Be brief.")
    for uid in ("alice", "bob", "root"):
        result = await library(client, uid)
        assert [(p["id"], p["shared"]) for p in result["presets"]] == [(preset_id, True)]
        assert result["mine"] == []
    (preset,) = (await library(client, "alice"))["presets"]
    assert set(preset) == {"id", "name", "body", "shared", "updated_at"}

    # Read-only on this surface, even for an admin identity: a preset id on
    # the user routes answers like a foreign id.
    for headers in (as_user("alice"), as_admin("root")):
        response = await client.put(
            f"/api/prompts/{preset_id}", json={"name": "Mine", "body": "now"}, headers=headers
        )
        assert response.status_code == 404
        response = await client.delete(f"/api/prompts/{preset_id}", headers=headers | JSON)
        assert response.status_code == 404
    assert (await library(client, "alice"))["presets"] == [preset]  # untouched


async def test_requires_identity(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/prompts")).status_code == 401
    response = await client.post("/api/prompts", json={"name": "x", "body": "y"})
    assert response.status_code == 401


# --- M3.5: the per-user row cap ------------------------------------------------


async def test_custom_prompts_cap_per_user(app: FastAPI, client: httpx.AsyncClient) -> None:
    """The 100th create succeeds, the 101st is a 422; presets and other
    users' rows are not counted, and deleting one row reopens the slot (the
    cap is what keeps a full library recoverable in-product)."""
    await seed_prompt(app, name="Preset", body="shared")
    ids = [
        (await create_prompt(client, name=f"p{i:03d}"))["id"] for i in range(PROMPTS_PER_OWNER_MAX)
    ]
    response = await client.post(
        "/api/prompts", json={"name": "one more", "body": "b"}, headers=as_user("alice")
    )
    assert response.status_code == 422
    assert response.json()["detail"] == f"at most {PROMPTS_PER_OWNER_MAX} prompts"
    mine = (await library(client))["mine"]
    assert len(mine) == PROMPTS_PER_OWNER_MAX
    assert "one more" not in {p["name"] for p in mine}

    await create_prompt(client, uid="bob")  # bob's count is his own
    response = await client.delete(f"/api/prompts/{ids[0]}", headers=as_user("alice") | JSON)
    assert response.status_code == 204
    await create_prompt(client, name="one more")


# --- M3.5: the list routes are bounded and projected ---------------------------


async def test_list_stops_at_the_cap_and_shrinks_by_deletion(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Rows that predate the cap are served bounded: a library of cap + 2
    lists cap rows, and deleting a listed one surfaces an unlisted one —
    the API path back under the cap."""
    for i in range(PROMPTS_PER_OWNER_MAX + 2):
        await seed_prompt(app, name=f"p{i:03d}", body="b", owner_uid="alice")
    listed = [p["id"] for p in (await library(client))["mine"]]
    assert len(listed) == PROMPTS_PER_OWNER_MAX
    response = await client.delete(f"/api/prompts/{listed[0]}", headers=as_user("alice") | JSON)
    assert response.status_code == 204
    again = [p["id"] for p in (await library(client))["mine"]]
    assert len(again) == PROMPTS_PER_OWNER_MAX
    assert len(set(listed) | set(again)) == PROMPTS_PER_OWNER_MAX + 1


async def test_list_routes_select_the_columns_they_return(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both list routes name their columns rather than ``*``: a row rides
    every list, so what the query pulls is what the response carries."""
    statements: list[str] = []
    real_connect = db.connect

    async def traced(path: Path) -> aiosqlite.Connection:
        connection = await real_connect(path)
        await connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(db, "connect", traced)
    await seed_prompt(app, name="Preset", body="shared")
    await create_prompt(client)
    assert (await client.get("/api/prompts", headers=as_user("alice"))).status_code == 200
    assert (await client.get("/api/admin/prompts", headers=as_admin())).status_code == 200
    selects = [
        s for s in statements if s.lstrip().upper().startswith("SELECT") and "FROM prompts" in s
    ]
    assert len(selects) >= 3  # presets + mine, then the admin list
    assert all("*" not in s for s in selects), selects
