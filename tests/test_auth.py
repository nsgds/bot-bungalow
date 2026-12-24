"""Fail-closed auth suite: identity resolution, admin gating, single-user mode,
lazy upsert, and the CSRF middleware."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from conftest import GROUPS_HEADER, UID_HEADER, as_admin, as_user, make_settings
from fake_openai import FakeOpenAI

from bungalow.config import Settings, load_settings
from bungalow.db import connect, db_path
from bungalow.main import create_app


@asynccontextmanager
async def client_for(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    """App + client for non-default settings (the shared fixtures cover the
    default header-mode app)."""
    application = create_app(settings, transport=FakeOpenAI().transport)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            yield c


async def fetch_user_row(settings: Settings, uid: str) -> dict[str, object] | None:
    db = await connect(db_path(settings.data_dir))
    try:
        cursor = await db.execute("SELECT * FROM users WHERE uid = ?", (uid,))
        row = await cursor.fetchone()
        return dict(row) if row else None
    finally:
        await db.close()


# --- header mode ---------------------------------------------------------------


async def test_headerless_request_is_401(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/me")
    assert response.status_code == 401


async def test_blank_uid_header_is_401(client: httpx.AsyncClient) -> None:
    # A present-but-empty header must not mint an identity.
    response = await client.get("/api/me", headers={UID_HEADER: "   "})
    assert response.status_code == 401


async def test_header_identity(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/me", headers=as_user("u-alice", "alice"))
    assert response.status_code == 200
    assert response.json() == {
        "uid": "u-alice",
        "username": "alice",
        "is_admin": False,
        "may_create_projects": True,
        "may_encrypt": False,
        "modes": {"project": True},
    }


async def test_username_defaults_to_uid(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/me", headers={UID_HEADER: "u-bob"})
    assert response.status_code == 200
    assert response.json() == {
        "uid": "u-bob",
        "username": "u-bob",
        "is_admin": False,
        "may_create_projects": True,
        "may_encrypt": False,
        "modes": {"project": True},
    }


async def test_admin_via_group(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/me", headers=as_admin("u-root"))
    assert response.json()["is_admin"] is True


async def test_group_list_split_and_stripped(client: httpx.AsyncClient) -> None:
    headers = {UID_HEADER: "u-eve", GROUPS_HEADER: " users |  admins | staff "}
    response = await client.get("/api/me", headers=headers)
    assert response.json()["is_admin"] is True
    # Substring of a real group name must not match.
    headers[GROUPS_HEADER] = "administrators|users"
    response = await client.get("/api/me", headers=headers)
    assert response.json()["is_admin"] is False


async def test_empty_admin_group_grants_no_admin(tmp_path: Path) -> None:
    # BUNGALOW_ADMIN_GROUP= (set but empty) must fail CLOSED: a groupless
    # header parses to no groups, and an empty group name never matches —
    # otherwise every authenticated user silently becomes admin.
    settings = make_settings(tmp_path / "data", admin_group="")
    async with client_for(settings) as client:
        for headers in (
            as_user("u-eve"),  # no groups header at all
            {UID_HEADER: "u-eve", GROUPS_HEADER: ""},  # present but empty
            {UID_HEADER: "u-eve", GROUPS_HEADER: "users|staff"},
        ):
            response = await client.get("/api/me", headers=headers)
            assert response.json()["is_admin"] is False, headers
            response = await client.get("/api/admin/endpoints", headers=headers)
            assert response.status_code == 403, headers
        # The admin_users fallback still works with an empty group.
    fallback = make_settings(tmp_path / "data2", admin_group="", admin_users=("u-carol",))
    async with client_for(fallback) as client:
        response = await client.get("/api/me", headers=as_user("u-carol"))
        assert response.json()["is_admin"] is True


def test_empty_admin_group_env_is_preserved() -> None:
    # An explicit empty value must NOT silently re-enable the "admins" default;
    # identity.py treats it as "no group grants admin".
    assert load_settings(env={"BUNGALOW_ADMIN_GROUP": ""}).admin_group == ""


async def test_admin_via_admin_users_fallback(tmp_path: Path) -> None:
    settings = make_settings(tmp_path / "data", admin_users=("u-carol",))
    async with client_for(settings) as client:
        response = await client.get("/api/me", headers=as_user("u-carol"))
        assert response.json()["is_admin"] is True
        response = await client.get("/api/me", headers=as_user("u-dave"))
        assert response.json()["is_admin"] is False


# --- single-user mode ----------------------------------------------------------


async def test_single_user_pair(tmp_path: Path) -> None:
    # The non-negotiable pair: mode off ⇒ headerless 401; mode on ⇒ identity is
    # exactly the configured user, and is admin.
    off = make_settings(tmp_path / "off")
    async with client_for(off) as client:
        assert (await client.get("/api/me")).status_code == 401

    on = make_settings(tmp_path / "on", single_user="me", allowed_hosts=("testserver",))
    async with client_for(on) as client:
        response = await client.get("/api/me")
        assert response.status_code == 200
        assert response.json() == {
            "uid": "me",
            "username": "me",
            "is_admin": True,
            "may_create_projects": True,
            "may_encrypt": False,
            "modes": {"project": False},
        }


async def test_single_user_ignores_headers(tmp_path: Path) -> None:
    settings = make_settings(tmp_path / "data", single_user="me", allowed_hosts=("testserver",))
    async with client_for(settings) as client:
        response = await client.get("/api/me", headers=as_user("u-mallory", "mallory"))
        assert response.json() == {
            "uid": "me",
            "username": "me",
            "is_admin": True,
            "may_create_projects": True,
            "may_encrypt": False,
            "modes": {"project": False},
        }
        assert await fetch_user_row(settings, "me") is not None
        assert await fetch_user_row(settings, "u-mallory") is None


def test_single_user_env_parsing() -> None:
    # Header mode is the default; an empty value must not enable the bypass.
    assert load_settings(env={}).single_user is None
    assert load_settings(env={"BUNGALOW_SINGLE_USER": ""}).single_user is None
    assert load_settings(env={"BUNGALOW_SINGLE_USER": "me"}).single_user == "me"


# --- lazy upsert ---------------------------------------------------------------


async def test_lazy_upsert_creates_row(client: httpx.AsyncClient, settings: Settings) -> None:
    assert await fetch_user_row(settings, "u-alice") is None
    await client.get("/api/me", headers=as_user("u-alice", "alice"))
    row = await fetch_user_row(settings, "u-alice")
    assert row is not None
    assert row["username"] == "alice"
    assert row["is_seen_admin"] == 0
    assert row["last_seen"]


async def test_lazy_upsert_updates_row(client: httpx.AsyncClient, settings: Settings) -> None:
    await client.get("/api/me", headers=as_user("u-alice", "alice"))
    first = await fetch_user_row(settings, "u-alice")
    assert first is not None
    # Rename + admin promotion refresh the same row; uid keying survives both.
    await client.get("/api/me", headers=as_admin("u-alice", "alice-renamed"))
    row = await fetch_user_row(settings, "u-alice")
    assert row is not None
    assert row["username"] == "alice-renamed"
    assert row["is_seen_admin"] == 1
    assert str(row["last_seen"]) >= str(first["last_seen"])


async def test_rejected_request_creates_no_row(
    client: httpx.AsyncClient, settings: Settings
) -> None:
    await client.get("/api/me")
    db = await connect(db_path(settings.data_dir))
    try:
        cursor = await db.execute("SELECT COUNT(*) AS n FROM users")
        row = await cursor.fetchone()
        assert row is not None and row["n"] == 0
    finally:
        await db.close()


# --- proxy shared secret --------------------------------------------------
# Opt-in: unset, header mode is exactly the suite above (that IS the control).
# Set, the secret is checked BEFORE the identity headers — a refused request
# writes no row — and single-user mode never looks at it.

SECRET_HEADER = "X-Bungalow-Proxy-Secret"
SECRET = "s3cret-value"


async def test_proxy_secret_missing_is_401_and_writes_no_row(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, proxy_secret=SECRET)
    async with client_for(settings) as c:
        response = await c.get("/api/me", headers=as_user("u-alice", "alice", ["admins"]))
        assert response.status_code == 401
        assert response.json()["detail"] == "missing proxy secret"
    # The lazy upsert must not fire for a refused request: forged identity
    # headers without the secret leave no trace in `users`.
    assert await fetch_user_row(settings, "u-alice") is None


async def test_proxy_secret_wrong_value_is_401(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, proxy_secret=SECRET)
    async with client_for(settings) as c:
        headers = {**as_user("u-alice", "alice", ["admins"]), SECRET_HEADER: "wrong"}
        response = await c.get("/api/me", headers=headers)
        assert response.status_code == 401
        assert response.json()["detail"] == "proxy secret mismatch"
        # The detail names the rule, never the expected value.
        assert SECRET not in response.text
        # A prefix is not a match either (the comparison is whole-value).
        headers[SECRET_HEADER] = SECRET[:-1]
        assert (await c.get("/api/me", headers=headers)).status_code == 401
    assert await fetch_user_row(settings, "u-alice") is None


async def test_proxy_secret_right_value_resolves_identity(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, proxy_secret=SECRET)
    async with client_for(settings) as c:
        headers = {**as_user("u-alice", "alice", ["admins"]), SECRET_HEADER: SECRET}
        response = await c.get("/api/me", headers=headers)
        assert response.status_code == 200
        assert response.json() == {
            "uid": "u-alice",
            "username": "alice",
            "is_admin": True,
            "may_create_projects": True,
            "may_encrypt": False,
            "modes": {"project": False},
        }
        # The secret alone is not an identity: the uid rule still applies after it.
        assert (await c.get("/api/me", headers={SECRET_HEADER: SECRET})).status_code == 401
    assert await fetch_user_row(settings, "u-alice") is not None


async def test_proxy_secret_header_name_is_configurable(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, proxy_secret=SECRET, proxy_secret_header="X-Gate")
    async with client_for(settings) as c:
        base = as_user("u-alice", "alice")
        assert (await c.get("/api/me", headers={**base, SECRET_HEADER: SECRET})).status_code == 401
        assert (await c.get("/api/me", headers={**base, "X-Gate": SECRET})).status_code == 200


async def test_proxy_secret_refusal_writes_nothing_on_a_write_route(tmp_path: Path) -> None:
    # The check sits ahead of the identity dependency on EVERY route, so a
    # refused mutation leaves no row of any kind — not only no `users` row.
    settings = make_settings(tmp_path, proxy_secret=SECRET)
    async with client_for(settings) as c:
        response = await c.post(
            "/api/conversations", json={}, headers=as_user("u-alice", "alice", ["admins"])
        )
        assert response.status_code == 401
    db = await connect(db_path(settings.data_dir))
    try:
        for table in ("users", "conversations"):
            cursor = await db.execute(f"SELECT COUNT(*) AS n FROM {table}")
            row = await cursor.fetchone()
            assert row is not None and row["n"] == 0, table
    finally:
        await db.close()


async def test_proxy_secret_empty_in_settings_is_off(tmp_path: Path) -> None:
    # A Settings built directly with "" (not through load_settings) is OFF,
    # never "require an empty header": a forged empty header must not pass a
    # check that a real one would fail.
    settings = make_settings(tmp_path, proxy_secret="")
    async with client_for(settings) as c:
        assert (await c.get("/api/me", headers=as_user("u-alice"))).status_code == 200


async def test_proxy_secret_ignored_in_single_user_mode(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path, single_user="me", proxy_secret=SECRET, allowed_hosts=("testserver",)
    )
    async with client_for(settings) as c:
        response = await c.get("/api/me")
        assert response.status_code == 200
        assert response.json()["uid"] == "me"


def test_proxy_secret_env_parsing() -> None:
    # Unset and set-but-empty are both OFF (a required empty secret would lock
    # out every compose deployment whose host has no value); a value is kept
    # verbatim; the header name follows the empty-means-default rule.
    assert load_settings(env={}).proxy_secret is None
    assert load_settings(env={"BUNGALOW_PROXY_SECRET": ""}).proxy_secret is None
    # Surrounding whitespace is stripped (the HTTP parser strips it from the
    # header value on the wire, so an unstripped value could never match) and
    # a whitespace-only value is off like an empty one.
    assert load_settings(env={"BUNGALOW_PROXY_SECRET": " x\n"}).proxy_secret == "x"
    assert load_settings(env={"BUNGALOW_PROXY_SECRET": "  "}).proxy_secret is None
    assert load_settings(env={}).proxy_secret_header == "X-Bungalow-Proxy-Secret"
    custom = load_settings(env={"BUNGALOW_PROXY_SECRET_HEADER": "X-Gate"})
    assert custom.proxy_secret_header == "X-Gate"


# --- CSRF middleware -----------------------------------------------------------
# Middleware runs before routing, so a nonexistent /api path exercises it in
# isolation: rejection statuses come from the middleware, 404 proves pass-through.


async def test_cross_site_mutation_rejected(client: httpx.AsyncClient) -> None:
    for method in ("POST", "PUT", "DELETE"):
        response = await client.request(
            method,
            "/api/anything",
            headers={"Sec-Fetch-Site": "cross-site", "Content-Type": "application/json"},
        )
        assert response.status_code == 403, method


async def test_cross_site_get_passes(client: httpx.AsyncClient) -> None:
    # Cross-site GETs are legitimate (top-level navigation); no state-changing
    # GETs exist.
    response = await client.get(
        "/api/me", headers={"Sec-Fetch-Site": "cross-site", **as_user("u-alice")}
    )
    assert response.status_code == 200


async def test_mutation_requires_json_content_type(client: httpx.AsyncClient) -> None:
    for headers in (
        {},  # bodyless DELETE-style: header absent
        {"Content-Type": "text/plain"},
        {"Content-Type": "multipart/form-data"},  # exempt only at an upload route path
    ):
        for method in ("POST", "PUT", "DELETE"):
            response = await client.request(method, "/api/anything", headers=headers)
            assert response.status_code == 415, (method, headers)


async def test_json_mutation_passes_through(client: httpx.AsyncClient) -> None:
    for content_type in ("application/json", "application/json; charset=utf-8"):
        response = await client.post(
            "/api/no-such-route",
            headers={"Content-Type": content_type, "Sec-Fetch-Site": "same-origin"},
        )
        # 404, or 405 when a built web/dist adds the GET-only SPA catch-all —
        # either proves the middleware passed the request to the router.
        assert response.status_code in (404, 405), content_type


# --- header bytes that aren't ASCII --------------------------------------------


def raw(**headers: str | bytes) -> list[tuple[bytes, bytes]]:
    """Headers as a proxy sends them: text as UTF-8, bytes as they are."""
    names = {"uid": UID_HEADER, "groups": GROUPS_HEADER}
    return [
        (
            names.get(name, name.replace("_", "-")).encode(),
            value if isinstance(value, bytes) else value.encode("utf-8"),
        )
        for name, value in headers.items()
    ]


async def test_names_and_groups_are_read_as_utf8_and_a_uid_as_ever(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path / "data", admin_group="Gérants", projects_group="Équipe", proxy_secret=None
    )
    name = settings.username_header.lower().replace("-", "_")
    async with client_for(settings) as client:
        me = await client.get(
            "/api/me", headers=raw(uid="u1", groups="Équipe|Gérants", **{name: "José 王"})
        )
        assert me.json()["username"] == "José 王"
        assert me.json()["is_admin"] is True
        assert me.json()["may_create_projects"] is True
        # Not UTF-8: as before.
        latin = await client.get("/api/me", headers=raw(uid="u1", **{name: b"Jos\xe9"}))
        assert latin.json()["username"] == "José"
        # The key of a person's data keeps the reading it was stored under.
        other = await client.get("/api/me", headers=raw(uid="josé"))
        assert other.json()["uid"] == "josé".encode().decode("latin-1")
        assert other.json()["username"] == "josé"  # shown as it is written


async def test_an_admin_and_a_secret_match_in_either_reading(tmp_path: Path) -> None:
    settings = make_settings(tmp_path / "data", admin_users=("josé",), proxy_secret="clé-secrète")
    secret = settings.proxy_secret_header.lower().replace("-", "_")
    async with client_for(settings) as client:
        for sent in ("clé-secrète", "clé-secrète".encode("latin-1")):
            me = await client.get("/api/me", headers=raw(uid="josé", **{secret: sent}))
            assert me.status_code == 200, me.text
            assert me.json()["is_admin"] is True
        wrong = await client.get("/api/me", headers=raw(uid="josé", **{secret: "cle-secrete"}))
        assert wrong.status_code == 401
