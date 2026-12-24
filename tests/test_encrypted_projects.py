"""Encrypted projects (E1): create, unlock, lock, change password; the key
cookie and its rules; sealed storage; the restart sweep. Files (E2) are in
test_encrypted_files.py."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import as_user, seed_model
from fastapi import FastAPI

from bungalow import codec, crypto, encryption, keyring, turns
from bungalow.db import connect, db_path

PASSWORD = "correct horse battery staple"
JSON = {"Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def fast_kdf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        crypto.KdfParams,
        "fresh",
        classmethod(lambda cls: cls(8, 1, 1, b"\x05" * 16)),
    )
    encryption._failures.clear()
    # A contended semaphore belongs to its loop, and each test has its own.
    monkeypatch.setattr(encryption, "_kdf_gate", asyncio.Semaphore(1))


async def https_client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver")


@pytest.fixture
async def web(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with await https_client(app) as c:
        yield c


async def allow(app: FastAPI, *uids: str, everyone: bool = False) -> None:
    rule = {"mode": "all"} if everyone else {"mode": "allow", "uids": list(uids)}
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(
            "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (encryption.SETTING_KEY, json.dumps(rule), datetime.now(UTC).isoformat()),
        )
        await db.commit()
    finally:
        await db.close()


async def create(
    client: httpx.AsyncClient, name: str = "Vault", uid: str = "alice", **extra: Any
) -> httpx.Response:
    body = {"name": name, "encrypted": True, "password": PASSWORD, **extra}
    return await client.post("/api/projects", json=body, headers=as_user(uid))


async def new_chat(client: httpx.AsyncClient, project_id: str, uid: str = "alice") -> str:
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model", "project_id": project_id},
        headers=as_user(uid),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def raw_db(app: FastAPI) -> aiosqlite.Connection:
    conn = await aiosqlite.connect(db_path(app.state.settings.data_dir))
    return conn


def key_cookie(client: httpx.AsyncClient, project_id: str) -> str | None:
    return client.cookies.get(keyring.COOKIE_PREFIX + project_id)


async def test_create_needs_the_allow_list(app: FastAPI, web: httpx.AsyncClient) -> None:
    me = await web.get("/api/me", headers=as_user("alice"))
    assert me.json()["may_encrypt"] is False
    response = await create(web)
    assert response.status_code == 403
    assert response.json()["detail"] == {"error": "encryption_not_allowed"}
    await allow(app, "bob")
    assert (await create(web)).status_code == 403
    await allow(app, everyone=True)
    assert (await web.get("/api/me", headers=as_user("alice"))).json()["may_encrypt"] is True


async def test_password_bounds_and_no_echo(app: FastAPI, web: httpx.AsyncClient) -> None:
    await allow(app, "alice")
    short = await create(web, password="short-pw")
    assert short.status_code == 422
    assert short.json()["detail"]["error"] == "password_length"
    assert "short-pw" not in short.text
    wrong_type = await create(web, password=12345678901234)
    assert wrong_type.status_code == 422
    assert "12345678901234" not in wrong_type.text
    long = await create(web, password="x" * 1025)
    assert long.status_code == 422


async def test_create_unlocks_and_stores_the_name_plain(
    app: FastAPI, web: httpx.AsyncClient
) -> None:
    await allow(app, "alice")
    response = await create(web, name="Vault ünï")
    assert response.status_code == 201, response.text
    project = response.json()
    assert project["name"] == "Vault ünï"
    assert project["encrypted"] is True and project["locked"] is False
    assert project["unlock_idle_at"] and project["unlock_ends_at"]
    pid = project["id"]
    cookie = key_cookie(web, pid)
    assert cookie and PASSWORD not in cookie
    set_cookie = response.headers["set-cookie"]
    for attribute in ("HttpOnly", "Secure", "SameSite=Strict", "Path=/"):
        assert attribute in set_cookie
    assert codec.is_encrypted(pid)
    conn = await raw_db(app)
    try:
        row = await (
            await conn.execute(
                "SELECT typeof(name), name, kdf, wrapped_key FROM projects WHERE id = ?", (pid,)
            )
        ).fetchone()
    finally:
        await conn.close()
    assert row[0] == "text" and row[1] == "Vault ünï"
    assert row[3][:3] == b"BKW"
    listed = (await web.get("/api/projects", headers=as_user("alice"))).json()
    assert [(p["name"], p["locked"]) for p in listed] == [("Vault ünï", False)]


async def test_locked_without_cookie(app: FastAPI, web: httpx.AsyncClient) -> None:
    await allow(app, "alice")
    await seed_model(app)
    pid = (await create(web)).json()["id"]
    chat = await new_chat(web, pid)
    async with await https_client(app) as other:
        listed = (await other.get("/api/projects", headers=as_user("alice"))).json()
        assert listed[0]["name"] == "Vault" and listed[0]["locked"] is True
        alone = (await other.get(f"/api/projects/{pid}", headers=as_user("alice"))).json()
        assert alone["name"] == "Vault" and alone["locked"] is True
        assert listed[0]["chat_count"] == 1
        for path in (
            f"/api/projects/{pid}/conversations",
            f"/api/conversations/{chat}",
        ):
            response = await other.get(path, headers=as_user("alice"))
            assert response.status_code == 423, (path, response.text)
            assert response.json() == {"detail": "project_locked", "project_id": pid}
        response = await other.post(
            f"/api/conversations/{chat}/messages", json={"content": "hi"}, headers=as_user("alice")
        )
        assert response.status_code == 423
        other.cookies.set(keyring.COOKIE_PREFIX + pid, key_cookie(web, pid) or "")
        response = await other.get(f"/api/conversations/{chat}", headers=as_user("mallory"))
        assert response.status_code == 404


async def test_rename_needs_the_key_and_stores_plain(app: FastAPI, web: httpx.AsyncClient) -> None:
    await allow(app, "alice")
    pid = (await create(web)).json()["id"]
    async with await https_client(app) as other:
        refused = await other.put(
            f"/api/projects/{pid}", json={"name": "Elsewhere"}, headers=as_user("alice")
        )
        assert refused.status_code == 423
    renamed = await web.put(
        f"/api/projects/{pid}", json={"name": "Attic"}, headers=as_user("alice")
    )
    assert renamed.status_code == 200 and renamed.json()["name"] == "Attic"
    conn = await raw_db(app)
    try:
        row = await (
            await conn.execute("SELECT typeof(name), name FROM projects WHERE id = ?", (pid,))
        ).fetchone()
    finally:
        await conn.close()
    assert row == ("text", "Attic")


async def test_locked_comes_from_the_key_not_the_name(app: FastAPI, web: httpx.AsyncClient) -> None:
    await allow(app, "alice")
    pid = (await create(web)).json()["id"]
    cookie = key_cookie(web, pid) or ""
    async with await https_client(app) as other:
        other.cookies.set(keyring.COOKIE_PREFIX + pid, cookie)
        listed = (await other.get("/api/projects", headers=as_user("alice"))).json()
        assert listed[0]["locked"] is False
        locked = await web.post(f"/api/projects/{pid}/lock", headers={**as_user("alice"), **JSON})
        assert locked.status_code == 204
        response = await other.get("/api/projects", headers=as_user("alice"))
        assert response.json()[0]["locked"] is True
        assert response.json()[0]["name"] == "Vault"
        assert f"{keyring.COOKIE_PREFIX}{pid}=; Max-Age=0" in response.headers.get("set-cookie", "")


async def test_a_chain_key_never_unlocks_the_list(app: FastAPI, web: httpx.AsyncClient) -> None:
    await allow(app, "alice")
    pid = (await create(web)).json()["id"]
    lease = keyring.keyring.lease(pid, "alice", key_cookie(web, pid))
    assert lease is not None
    token = keyring.open_scope()
    try:
        keyring.hold(lease)
        assert keyring.arm_chain("chain-1", pid)
    finally:
        keyring.close_scope(token)
    try:
        assert keyring.chain_key("chain-1") is not None
        async with await https_client(app) as other:
            listed = (await other.get("/api/projects", headers=as_user("alice"))).json()
        assert listed[0]["locked"] is True
    finally:
        keyring.drop_chain("chain-1")


async def test_a_name_sealed_before_032_opens_at_unlock(
    app: FastAPI, web: httpx.AsyncClient
) -> None:
    await allow(app, "alice")
    pid = (await create(web)).json()["id"]
    lease = keyring.keyring.lease(pid, "alice", key_cookie(web, pid))
    assert lease is not None
    sealed = crypto.seal_text(bytes(lease.key), pid, "Old vault")
    conn = await raw_db(app)
    try:
        await conn.execute("UPDATE projects SET name = ? WHERE id = ?", (sealed, pid))
        await conn.commit()
        before = await (
            await conn.execute("SELECT updated_at FROM projects WHERE id = ?", (pid,))
        ).fetchone()
    finally:
        await conn.close()
    assert (await web.get("/api/projects", headers=as_user("alice"))).json()[0][
        "name"
    ] == "Old vault"
    locked = await web.post(f"/api/projects/{pid}/lock", headers={**as_user("alice"), **JSON})
    assert locked.status_code == 204
    shown = (await web.get("/api/projects", headers=as_user("alice"))).json()[0]
    assert shown["name"] is None and shown["locked"] is True
    wrong = await web.post(
        f"/api/projects/{pid}/unlock",
        json={"password": "not the password"},
        headers=as_user("alice"),
    )
    assert wrong.status_code == 403
    conn = await raw_db(app)
    try:
        still = await (
            await conn.execute("SELECT typeof(name) FROM projects WHERE id = ?", (pid,))
        ).fetchone()
    finally:
        await conn.close()
    assert still == ("blob",)
    right = await web.post(
        f"/api/projects/{pid}/unlock", json={"password": PASSWORD}, headers=as_user("alice")
    )
    assert right.status_code == 200, right.text
    conn = await raw_db(app)
    try:
        after = await (
            await conn.execute(
                "SELECT typeof(name), name, updated_at FROM projects WHERE id = ?", (pid,)
            )
        ).fetchone()
    finally:
        await conn.close()
    assert after == ("text", "Old vault", before[0])
    async with await https_client(app) as other:
        listed = (await other.get("/api/projects", headers=as_user("alice"))).json()
    assert listed[0]["name"] == "Old vault" and listed[0]["locked"] is True


async def test_chat_round_trip_is_sealed(app: FastAPI, web: httpx.AsyncClient) -> None:
    await allow(app, "alice")
    await seed_model(app)
    pid = (await create(web)).json()["id"]
    chat = await new_chat(web, pid)
    response = await web.post(
        f"/api/conversations/{chat}/messages",
        json={"content": "the canary sings"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201, response.text
    draft = await web.put(
        f"/api/conversations/{chat}/draft",
        json={"draft": "half a thought"},
        headers=as_user("alice"),
    )
    assert draft.status_code == 200
    renamed = await web.put(
        f"/api/conversations/{chat}", json={"title": "Secret title"}, headers=as_user("alice")
    )
    assert renamed.status_code == 200
    detail = (await web.get(f"/api/conversations/{chat}", headers=as_user("alice"))).json()
    assert detail["messages"][0]["content"] == "the canary sings"
    assert detail["title"] == "Secret title" and detail["draft"] == "half a thought"
    assert detail["tools"] is None
    conn = await raw_db(app)
    try:
        kinds = await (
            await conn.execute(
                "SELECT DISTINCT typeof(content) FROM messages WHERE conversation_id = ?", (chat,)
            )
        ).fetchall()
        chat_row = await (
            await conn.execute(
                "SELECT typeof(title), typeof(draft) FROM conversations WHERE id = ?", (chat,)
            )
        ).fetchone()
    finally:
        await conn.close()
    assert kinds == [("blob",)]
    assert chat_row == ("blob", "blob")


async def test_lock_unlock_and_wrong_password(app: FastAPI, web: httpx.AsyncClient) -> None:
    await allow(app, "alice")
    await seed_model(app)
    pid = (await create(web)).json()["id"]
    chat = await new_chat(web, pid)
    locked = await web.post(f"/api/projects/{pid}/lock", headers={**as_user("alice"), **JSON})
    assert locked.status_code == 204
    assert key_cookie(web, pid) is None
    assert (
        await web.get(f"/api/conversations/{chat}", headers=as_user("alice"))
    ).status_code == 423
    wrong = await web.post(
        f"/api/projects/{pid}/unlock",
        json={"password": "not the password"},
        headers=as_user("alice"),
    )
    assert wrong.status_code == 403 and wrong.json()["detail"] == {"error": "wrong_password"}
    right = await web.post(
        f"/api/projects/{pid}/unlock", json={"password": PASSWORD}, headers=as_user("alice")
    )
    assert right.status_code == 200, right.text
    assert set(right.json()) == {"unlock_idle_at", "unlock_ends_at"}
    assert (
        await web.get(f"/api/conversations/{chat}", headers=as_user("alice"))
    ).status_code == 200


async def test_unlock_rate_limit(app: FastAPI, web: httpx.AsyncClient) -> None:
    await allow(app, "alice")
    pid = (await create(web)).json()["id"]
    for _ in range(encryption.FAILURES_PER_MINUTE):
        response = await web.post(
            f"/api/projects/{pid}/unlock",
            json={"password": "wrong password!"},
            headers=as_user("alice"),
        )
        assert response.status_code == 403
    response = await web.post(
        f"/api/projects/{pid}/unlock", json={"password": PASSWORD}, headers=as_user("alice")
    )
    assert response.status_code == 429 and "retry-after" in response.headers


async def test_password_change_ends_other_unlocks(app: FastAPI, web: httpx.AsyncClient) -> None:
    await allow(app, "alice")
    await seed_model(app)
    pid = (await create(web)).json()["id"]
    chat = await new_chat(web, pid)
    async with await https_client(app) as phone:
        unlocked = await phone.post(
            f"/api/projects/{pid}/unlock", json={"password": PASSWORD}, headers=as_user("alice")
        )
        assert unlocked.status_code == 200
        changed = await web.put(
            f"/api/projects/{pid}/password",
            json={"old": PASSWORD, "new": "a brand new passphrase"},
            headers=as_user("alice"),
        )
        assert changed.status_code == 200, changed.text
        gone = await phone.get(f"/api/conversations/{chat}", headers=as_user("alice"))
        assert gone.status_code == 423
        assert keyring.COOKIE_PREFIX + pid in gone.headers.get("set-cookie", "")
        assert (
            await web.get(f"/api/conversations/{chat}", headers=as_user("alice"))
        ).status_code == 200
        old = await phone.post(
            f"/api/projects/{pid}/unlock", json={"password": PASSWORD}, headers=as_user("alice")
        )
        assert old.status_code == 403
        new = await phone.post(
            f"/api/projects/{pid}/unlock",
            json={"password": "a brand new passphrase"},
            headers=as_user("alice"),
        )
        assert new.status_code == 200


async def test_cross_site_key_requests_refused_on_api_only(
    app: FastAPI, web: httpx.AsyncClient
) -> None:
    await allow(app, "alice")
    pid = (await create(web)).json()["id"]
    for site in ("same-site", "cross-site"):
        response = await web.get(
            "/api/projects", headers={**as_user("alice"), "Sec-Fetch-Site": site}
        )
        assert response.status_code == 403
        assert response.json() == {"detail": "cross_site_key"}
    for site in ("same-origin", "none"):
        response = await web.get(
            "/api/projects", headers={**as_user("alice"), "Sec-Fetch-Site": site}
        )
        assert response.status_code == 200
    for path in ("/", f"/p/{pid}"):
        response = await web.get(path, headers={"Sec-Fetch-Site": "same-site"})
        assert response.status_code != 403


async def test_stale_cookies_are_cleared(app: FastAPI, web: httpx.AsyncClient) -> None:
    web.cookies.set(keyring.COOKIE_PREFIX + "gone", "AAAA")
    response = await web.get("/api/projects", headers=as_user("alice"))
    assert response.status_code == 200
    assert f"{keyring.COOKIE_PREFIX}gone=; Max-Age=0" in response.headers.get("set-cookie", "")


async def test_files_open_with_the_key(app: FastAPI, web: httpx.AsyncClient) -> None:
    await allow(app, "alice")
    await seed_model(app)
    pid = (await create(web)).json()["id"]
    chat = await new_chat(web, pid)
    response = await web.get(f"/api/projects/{pid}/folders", headers=as_user("alice"))
    assert response.status_code == 200
    response = await web.post(
        f"/api/conversations/{chat}/messages",
        json={"content": "with a file", "attachment_ids": ["a" * 32]},
        headers=as_user("alice"),
    )
    assert response.status_code == 404


async def test_delete_without_the_key(app: FastAPI, web: httpx.AsyncClient) -> None:
    await allow(app, "alice")
    await seed_model(app)
    pid = (await create(web)).json()["id"]
    chat = await new_chat(web, pid)
    assert (
        await web.post(
            f"/api/conversations/{chat}/messages", json={"content": "x"}, headers=as_user("alice")
        )
    ).status_code == 201
    other_chat = await new_chat(web, pid)
    async with await https_client(app) as other:
        gone = await other.delete(
            f"/api/conversations/{other_chat}", headers={**as_user("alice"), **JSON}
        )
        assert gone.status_code in (200, 204), gone.text
        deleted = await other.delete(f"/api/projects/{pid}", headers={**as_user("alice"), **JSON})
        assert deleted.status_code == 204, deleted.text
    # Still marked: work that outlives the delete never takes the plain path.
    assert codec.is_encrypted(pid)
    conn = await raw_db(app)
    try:
        counts = await (
            await conn.execute(
                "SELECT (SELECT count(*) FROM projects), (SELECT count(*) FROM conversations),"
                " (SELECT count(*) FROM messages)"
            )
        ).fetchone()
    finally:
        await conn.close()
    assert counts == (0, 0, 0)


async def test_restart_sweep_waits_for_unlock(app: FastAPI, web: httpx.AsyncClient) -> None:
    """A turn left unfinished (a kill mid-reply) in a locked project stays as
    it is through the keyless sweep, and goes back to the draft at unlock."""
    await allow(app, "alice")
    await seed_model(app)
    pid = (await create(web)).json()["id"]
    chat = await new_chat(web, pid)
    key = bytes(keyring.key_for(pid)) if keyring.has_key(pid) else None
    assert key is None
    lease = keyring.keyring.lease(pid, "alice", key_cookie(web, pid))
    assert lease is not None
    sealed = crypto.seal_text(bytes(lease.key), pid, "words cut off")
    call = crypto.seal_text(bytes(lease.key), pid, json.dumps([{"id": "c1"}]))
    lease.release()
    conn = await raw_db(app)
    try:
        await conn.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
            " VALUES ('u1', ?, 'user', ?, '2026-01-01T00:00:00', 'u1')",
            (chat, sealed),
        )
        await conn.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id,"
            " tool_calls) VALUES ('a1', ?, 'assistant', '', '2026-01-01T00:00:01', 'u1', ?)",
            (chat, call),
        )
        await conn.commit()
    finally:
        await conn.close()
    keyring.keyring.lock(pid)
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        swept = await turns.sweep_unfinished(conn, app.state.settings.data_dir)
        assert swept.count == 0
        assert await turns.unfinished_turns(conn, [chat]) == [(chat, "u1")]
    finally:
        await conn.close()
    unlocked = await web.post(
        f"/api/projects/{pid}/unlock", json={"password": PASSWORD}, headers=as_user("alice")
    )
    assert unlocked.status_code == 200
    detail = (await web.get(f"/api/conversations/{chat}", headers=as_user("alice"))).json()
    assert detail["messages"] == [] and detail["draft"] == "words cut off"
    conn = await raw_db(app)
    try:
        kind = await (
            await conn.execute("SELECT typeof(draft) FROM conversations WHERE id = ?", (chat,))
        ).fetchone()
    finally:
        await conn.close()
    assert kind == ("blob",)


async def test_unlock_sweep_leaves_a_live_turn(
    app: FastAPI, web: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock while a reply runs, unlock before it ends: the unlock's sweep
    leaves the running turn alone."""
    from bungalow.streamhub import hub

    await allow(app, "alice")
    await seed_model(app)
    pid = (await create(web)).json()["id"]
    chat = await new_chat(web, pid)
    lease = keyring.keyring.lease(pid, "alice", key_cookie(web, pid))
    assert lease is not None
    sealed = crypto.seal_text(bytes(lease.key), pid, "still running")
    call = crypto.seal_text(bytes(lease.key), pid, "[]")
    lease.release()
    conn = await raw_db(app)
    try:
        await conn.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
            " VALUES ('u1', ?, 'user', ?, '2026-01-01T00:00:00', 'u1')",
            (chat, sealed),
        )
        await conn.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id,"
            " tool_calls) VALUES ('a1', ?, 'assistant', '', '2026-01-01T00:00:01', 'u1', ?)",
            (chat, call),
        )
        await conn.commit()
    finally:
        await conn.close()
    await web.post(f"/api/projects/{pid}/lock", headers={**as_user("alice"), **JSON})
    monkeypatch.setattr(hub, "busy", lambda conversation_id: conversation_id == chat)
    unlocked = await web.post(
        f"/api/projects/{pid}/unlock", json={"password": PASSWORD}, headers=as_user("alice")
    )
    assert unlocked.status_code == 200
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        assert await turns.unfinished_turns(conn, [chat]) == [(chat, "u1")]
    finally:
        await conn.close()


async def test_plain_projects_unchanged(app: FastAPI, web: httpx.AsyncClient) -> None:
    await seed_model(app)
    response = await web.post("/api/projects", json={"name": "Plain"}, headers=as_user("alice"))
    assert response.status_code == 201
    project = response.json()
    assert project["encrypted"] is False and project["locked"] is False
    assert "set-cookie" not in response.headers
    chat = await new_chat(web, project["id"])
    assert (
        await web.post(
            f"/api/conversations/{chat}/messages",
            json={"content": "plain words"},
            headers=as_user("alice"),
        )
    ).status_code == 201
    conn = await raw_db(app)
    try:
        kinds = await (
            await conn.execute(
                "SELECT DISTINCT typeof(content) FROM messages WHERE conversation_id = ?", (chat,)
            )
        ).fetchall()
    finally:
        await conn.close()
    assert kinds == [("text",)]
    lock = await web.post(
        f"/api/projects/{project['id']}/lock", headers={**as_user("alice"), **JSON}
    )
    assert lock.status_code == 409


async def test_validation_errors_never_echo_a_password(
    app: FastAPI, web: httpx.AsyncClient
) -> None:
    response = await web.post(
        "/api/projects", json={"encrypted": True, "password": PASSWORD}, headers=as_user("alice")
    )
    assert response.status_code == 422
    assert PASSWORD not in response.text
    response = await web.post(
        "/api/projects/abc/unlock",
        content=json.dumps([PASSWORD]),
        headers={**as_user("alice"), **JSON},
    )
    assert response.status_code == 422
    assert PASSWORD not in response.text


async def test_a_sealed_name_that_does_not_open_stays_and_unlock_works(
    app: FastAPI, web: httpx.AsyncClient
) -> None:
    await allow(app, "alice")
    pid = (await create(web)).json()["id"]
    damaged = crypto.seal_text(crypto.new_key(), pid, "Other key")
    conn = await raw_db(app)
    try:
        await conn.execute("UPDATE projects SET name = ? WHERE id = ?", (damaged, pid))
        await conn.commit()
    finally:
        await conn.close()
    locked = await web.post(f"/api/projects/{pid}/lock", headers={**as_user("alice"), **JSON})
    assert locked.status_code == 204
    right = await web.post(
        f"/api/projects/{pid}/unlock", json={"password": PASSWORD}, headers=as_user("alice")
    )
    assert right.status_code == 200, right.text
    conn = await raw_db(app)
    try:
        row = await (
            await conn.execute("SELECT name FROM projects WHERE id = ?", (pid,))
        ).fetchone()
    finally:
        await conn.close()
    assert row[0] == damaged
    listed = await web.get("/api/projects", headers=as_user("alice"))
    assert listed.status_code == 200 and listed.json()[0]["name"] is None
    alone = await web.get(f"/api/projects/{pid}", headers=as_user("alice"))
    assert alone.status_code == 200 and alone.json()["locked"] is False


async def test_a_sealed_draft_is_compared_by_its_text(app: FastAPI, web: httpx.AsyncClient) -> None:
    await allow(app, "alice")
    await seed_model(app)
    pid = (await create(web)).json()["id"]
    url = f"/api/conversations/{await new_chat(web, pid)}/draft"

    async def save(draft: str, seen: str) -> httpx.Response:
        return await web.put(url, json={"draft": draft, "seen": seen}, headers=as_user("alice"))

    assert (await save("start", "")).status_code == 200
    assert (await save("start, more", "start")).status_code == 200
    stale = await save("start.", "start")
    assert stale.status_code == 409
    assert stale.json()["detail"] == {"error": "draft_changed", "draft": "start, more"}
    assert (await web.get(url, headers=as_user("alice"))).json()["draft"] == "start, more"
    await web.post(
        f"/api/projects/{pid}/lock",
        headers={**as_user("alice"), "Content-Type": "application/json"},
    )
    assert (await web.get(url, headers=as_user("alice"))).status_code == 423
    assert (await save("start.", "start, more")).status_code == 423
