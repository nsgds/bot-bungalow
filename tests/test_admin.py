"""Admin API suite: endpoint CRUD, non-admin gating, api_key masking,
discovery merge badges, model_settings upsert, reasoning fragments (M1)."""

from typing import Any

import httpx
from conftest import as_admin, as_user
from fake_openai import FakeOpenAI

from bungalow.config import Settings, load_settings
from bungalow.db import connect, db_path

# The CSRF middleware requires this on every mutating request, bodyless DELETEs
# included; httpx only sets it by itself when a json= body is present.
JSON = {"Content-Type": "application/json"}


async def create_endpoint(client: httpx.AsyncClient, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"name": "local", "base_url": "http://llm.internal:8000"}
    body.update(overrides)
    resp = await client.post("/api/admin/endpoints", json=body, headers=as_admin())
    assert resp.status_code == 201, resp.text
    return resp.json()


async def put_model(
    client: httpx.AsyncClient, endpoint_id: str, model: str, **fields: Any
) -> httpx.Response:
    return await client.put(
        f"/api/admin/endpoints/{endpoint_id}/models/{model}",
        json=fields,
        headers=as_admin(),
    )


# --- config parsing -------------------------------------------------------------


def test_admin_users_fallback_parsing() -> None:
    settings = load_settings(env={"BUNGALOW_ADMIN_USERS": "alice, bob ,,"})
    assert settings.admin_users == ("alice", "bob")


def test_admin_defaults() -> None:
    settings = load_settings(env={})
    assert settings.admin_group == "admins"
    assert settings.admin_users == ()


# --- endpoint CRUD --------------------------------------------------------------


async def test_endpoint_crud(client: httpx.AsyncClient) -> None:
    created = await create_endpoint(client, name="router")
    assert created["name"] == "router"
    assert created["base_url"] == "http://llm.internal:8000"
    assert created["api_key"] is None
    assert created["output_cap_param"] == "max_tokens"
    assert created["send_include_usage"] is True

    resp = await client.get("/api/admin/endpoints", headers=as_admin())
    assert resp.status_code == 200
    assert [row["id"] for row in resp.json()] == [created["id"]]

    resp = await client.put(
        f"/api/admin/endpoints/{created['id']}",
        json={
            "name": "renamed",
            "base_url": "http://other.internal:9000",
            "output_cap_param": "max_completion_tokens",
            "send_include_usage": False,
        },
        headers=as_admin(),
    )
    assert resp.status_code == 200
    updated = resp.json()
    assert updated["name"] == "renamed"
    assert updated["base_url"] == "http://other.internal:9000"
    assert updated["output_cap_param"] == "max_completion_tokens"
    assert updated["send_include_usage"] is False

    resp = await client.delete(f"/api/admin/endpoints/{created['id']}", headers=as_admin() | JSON)
    assert resp.status_code == 204
    resp = await client.get("/api/admin/endpoints", headers=as_admin())
    assert resp.json() == []
    resp = await client.get(f"/api/admin/endpoints/{created['id']}", headers=as_admin())
    assert resp.status_code == 404


async def test_unparseable_base_url_rejected_at_write(client: httpx.AsyncClient) -> None:
    # Defense in depth; upstream.py additionally degrades bad stored rows.
    bad = {"name": "bad", "base_url": "http://[::1"}
    resp = await client.post("/api/admin/endpoints", json=bad, headers=as_admin())
    assert resp.status_code == 422

    endpoint = await create_endpoint(client)
    resp = await client.put(
        f"/api/admin/endpoints/{endpoint['id']}", json=bad, headers=as_admin()
    )
    assert resp.status_code == 422


async def test_delete_endpoint_with_conversations_is_409(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """A conversation's pinned endpoint must keep resolving: deletion is
    refused (409) while conversations reference it, and nothing is lost."""
    endpoint = await create_endpoint(client)
    resp = await put_model(client, endpoint["id"], "test-model", context_length=8192, enabled=True)
    assert resp.status_code == 200
    resp = await client.post(
        "/api/conversations",
        json={"endpoint_id": endpoint["id"], "model": "test-model"},
        headers=as_user("alice"),
    )
    assert resp.status_code == 201
    conversation_id = resp.json()["id"]

    resp = await client.delete(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin() | JSON)
    assert resp.status_code == 409

    resp = await client.get(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin())
    assert resp.status_code == 200  # the endpoint row survived
    resp = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    assert resp.status_code == 200  # and the conversation still opens


async def test_update_unknown_endpoint_404(client: httpx.AsyncClient) -> None:
    resp = await client.put(
        "/api/admin/endpoints/nope",
        json={"name": "x", "base_url": "http://x.internal"},
        headers=as_admin(),
    )
    assert resp.status_code == 404
    resp = await client.delete("/api/admin/endpoints/nope", headers=as_admin() | JSON)
    assert resp.status_code == 404


# --- admin gating ---------------------------------------------------------------


async def test_non_admin_403(client: httpx.AsyncClient) -> None:
    endpoint = await create_endpoint(client)
    eid = endpoint["id"]
    body = {"name": "x", "base_url": "http://x.internal"}
    attempts: list[tuple[str, str, dict[str, Any] | None]] = [
        ("GET", "/api/admin/endpoints", None),
        ("POST", "/api/admin/endpoints", body),
        ("GET", f"/api/admin/endpoints/{eid}", None),
        ("PUT", f"/api/admin/endpoints/{eid}", body),
        ("DELETE", f"/api/admin/endpoints/{eid}", None),
        ("PUT", f"/api/admin/endpoints/{eid}/models/m", {"context_length": 8192}),
        ("DELETE", f"/api/admin/endpoints/{eid}/models/m", None),
    ]
    for method, url, json_body in attempts:
        resp = await client.request(method, url, json=json_body, headers=as_user("bob") | JSON)
        assert resp.status_code == 403, (method, url, resp.status_code)

    # The gated attempts changed nothing.
    resp = await client.get(f"/api/admin/endpoints/{eid}", headers=as_admin())
    assert resp.status_code == 200
    assert resp.json()["name"] == "local"


# --- api_key masking ------------------------------------------------------------


async def test_api_key_masked(client: httpx.AsyncClient) -> None:
    created = await create_endpoint(client, api_key="sk-verysecret-9876")
    assert created["api_key"] == "****9876"

    resp = await client.get("/api/admin/endpoints", headers=as_admin())
    assert resp.json()[0]["api_key"] == "****9876"
    assert "verysecret" not in resp.text

    resp = await client.get(f"/api/admin/endpoints/{created['id']}", headers=as_admin())
    assert resp.json()["api_key"] == "****9876"
    assert "verysecret" not in resp.text


async def test_api_key_update_keep_clear_replace(client: httpx.AsyncClient) -> None:
    created = await create_endpoint(client, api_key="sk-abcd1234")
    base = {"name": "local", "base_url": "http://llm.internal:8000"}
    url = f"/api/admin/endpoints/{created['id']}"

    # api_key omitted → stored key kept.
    resp = await client.put(url, json=base, headers=as_admin())
    assert resp.json()["api_key"] == "****1234"

    # Empty string → cleared.
    resp = await client.put(url, json=base | {"api_key": ""}, headers=as_admin())
    assert resp.json()["api_key"] is None

    # New value → replaced (and still masked).
    resp = await client.put(url, json=base | {"api_key": "sk-new-key-7777"}, headers=as_admin())
    assert resp.json()["api_key"] == "****7777"


# --- discovery merge ------------------------------------------------------------


async def test_discovery_merge_badges(client: httpx.AsyncClient, fake_openai: FakeOpenAI) -> None:
    fake_openai.models = ["alpha", "beta"]
    endpoint = await create_endpoint(client)
    for model in ("beta", "gamma"):
        resp = await put_model(client, endpoint["id"], model, context_length=32768, enabled=True)
        assert resp.status_code == 200, resp.text

    resp = await client.get(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin())
    assert resp.status_code == 200
    body = resp.json()
    assert body["reachable"] is True
    assert [m["model"] for m in body["models"]] == ["alpha", "beta", "gamma"]
    by_model = {m["model"]: m for m in body["models"]}

    assert by_model["alpha"]["status"] == "new"
    assert by_model["alpha"]["enabled"] is False
    assert by_model["alpha"]["settings"] is None

    assert by_model["beta"]["status"] == "ok"
    assert by_model["beta"]["enabled"] is True
    assert by_model["beta"]["settings"]["context_length"] == 32768

    assert by_model["gamma"]["status"] == "not_listed"
    assert by_model["gamma"]["enabled"] is True
    assert by_model["gamma"]["settings"]["context_length"] == 32768


async def test_discovery_unreachable_keeps_settings(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    fake_openai.models = ["alpha"]
    endpoint = await create_endpoint(client)
    assert (
        await put_model(client, endpoint["id"], "alpha", context_length=8192)
    ).status_code == 200

    fake_openai.down = True
    resp = await client.get(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin())
    assert resp.status_code == 200
    body = resp.json()
    assert body["reachable"] is False
    assert len(body["models"]) == 1
    entry = body["models"][0]
    assert entry["model"] == "alpha"
    assert entry["status"] == "not_listed"
    assert entry["settings"]["context_length"] == 8192


async def test_settings_survive_model_vanishing(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    fake_openai.models = ["ephemeral"]
    endpoint = await create_endpoint(client)
    assert (
        await put_model(client, endpoint["id"], "ephemeral", context_length=4096, enabled=True)
    ).status_code == 200

    fake_openai.models = []
    resp = await client.get(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin())
    entry = resp.json()["models"][0]
    assert entry["status"] == "not_listed"
    assert entry["enabled"] is True
    assert entry["settings"]["context_length"] == 4096

    fake_openai.models = ["ephemeral"]
    resp = await client.get(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin())
    entry = resp.json()["models"][0]
    assert entry["status"] == "ok"
    assert entry["settings"]["context_length"] == 4096


# --- model_settings upsert ------------------------------------------------------


async def test_context_length_mandatory(client: httpx.AsyncClient) -> None:
    endpoint = await create_endpoint(client)
    resp = await put_model(client, endpoint["id"], "m", enabled=True)
    assert resp.status_code == 422


async def test_model_settings_defaults_and_update(client: httpx.AsyncClient) -> None:
    endpoint = await create_endpoint(client)
    resp = await put_model(client, endpoint["id"], "m", context_length=8192)
    assert resp.status_code == 200
    row = resp.json()
    assert row["enabled"] is False
    assert row["vision"] is False
    assert row["max_output_tokens"] == 4096
    assert row["extended_max_output_tokens"] == 16384
    assert row["display_name"] is None

    resp = await put_model(
        client, endpoint["id"], "m", context_length=16384, enabled=True, display_name="M"
    )
    updated = resp.json()
    assert updated["id"] == row["id"]  # upsert updates in place
    assert updated["context_length"] == 16384
    assert updated["enabled"] is True
    assert updated["display_name"] == "M"


async def test_model_settings_unknown_endpoint_404(client: httpx.AsyncClient) -> None:
    resp = await put_model(client, "nope", "m", context_length=8192)
    assert resp.status_code == 404


async def test_delete_model_settings_explicit(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    endpoint = await create_endpoint(client)
    assert (
        await put_model(client, endpoint["id"], "test-model", context_length=8192)
    ).status_code == 200

    url = f"/api/admin/endpoints/{endpoint['id']}/models/test-model"
    resp = await client.delete(url, headers=as_admin() | JSON)
    assert resp.status_code == 204

    resp = await client.get(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin())
    entry = resp.json()["models"][0]
    assert entry["status"] == "new"
    assert entry["settings"] is None

    resp = await client.delete(url, headers=as_admin() | JSON)
    assert resp.status_code == 404


# --- reasoning fragments (M1) ---------------------------------------------------


async def test_endpoint_fragments_default_inert(client: httpx.AsyncClient) -> None:
    """Unconfigured fragments ship as '{}' — the toggle is inert, visibly so."""
    created = await create_endpoint(client)
    assert created["reasoning_on_json"] == "{}"
    assert created["reasoning_off_json"] == "{}"

    resp = await client.get("/api/admin/endpoints", headers=as_admin())
    assert resp.json()[0]["reasoning_on_json"] == "{}"
    assert resp.json()[0]["reasoning_off_json"] == "{}"

    resp = await client.get(f"/api/admin/endpoints/{created['id']}", headers=as_admin())
    assert resp.json()["reasoning_on_json"] == "{}"
    assert resp.json()["reasoning_off_json"] == "{}"


async def test_endpoint_fragments_set_and_clear(client: httpx.AsyncClient) -> None:
    on = '{"chat_template_kwargs": {"enable_thinking": true}}'
    off = '{"chat_template_kwargs": {"enable_thinking": false}}'
    created = await create_endpoint(client, reasoning_on_json=on, reasoning_off_json=off)
    assert created["reasoning_on_json"] == on
    assert created["reasoning_off_json"] == off

    url = f"/api/admin/endpoints/{created['id']}"
    base = {"name": "local", "base_url": "http://llm.internal:8000"}

    resp = await client.put(
        url, json=base | {"reasoning_on_json": '{"reasoning_effort": "high"}'}, headers=as_admin()
    )
    assert resp.status_code == 200
    updated = resp.json()
    assert updated["reasoning_on_json"] == '{"reasoning_effort": "high"}'
    # PUT replaces the mutable fields: an omitted fragment resets to inert.
    assert updated["reasoning_off_json"] == "{}"

    resp = await client.put(url, json=base, headers=as_admin())
    assert resp.json()["reasoning_on_json"] == "{}"
    assert resp.json()["reasoning_off_json"] == "{}"


async def test_endpoint_fragment_invalid_422(client: httpx.AsyncClient) -> None:
    good = {"name": "x", "base_url": "http://x.internal"}
    for bad in ('{"unterminated": ', "[]", '"a string"', "3", "true", "", None):
        resp = await client.post(
            "/api/admin/endpoints",
            json=good | {"reasoning_on_json": bad},
            headers=as_admin(),
        )
        assert resp.status_code == 422, (bad, resp.status_code)
        resp = await client.post(
            "/api/admin/endpoints",
            json=good | {"reasoning_off_json": bad},
            headers=as_admin(),
        )
        assert resp.status_code == 422, (bad, resp.status_code)

    endpoint = await create_endpoint(client)
    resp = await client.put(
        f"/api/admin/endpoints/{endpoint['id']}",
        json=good | {"reasoning_on_json": "not json"},
        headers=as_admin(),
    )
    assert resp.status_code == 422
    # The rejected write changed nothing.
    resp = await client.get(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin())
    assert resp.json()["reasoning_on_json"] == "{}"


async def test_model_fragments_inherit_vs_override(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """NULL on the model row is the only inherit signal; the endpoint's own
    values stay visible alongside, so GET shows which applies."""
    endpoint_on = '{"chat_template_kwargs": {"enable_thinking": true}}'
    endpoint = await create_endpoint(client, reasoning_on_json=endpoint_on)
    fake_openai.models = ["m"]

    resp = await put_model(client, endpoint["id"], "m", context_length=8192)
    assert resp.status_code == 200
    row = resp.json()
    assert row["reasoning_on_json"] is None  # inherit
    assert row["reasoning_off_json"] is None

    override = '{"reasoning_effort": "low"}'
    resp = await put_model(
        client, endpoint["id"], "m", context_length=8192, reasoning_on_json=override
    )
    row = resp.json()
    assert row["reasoning_on_json"] == override
    assert row["reasoning_off_json"] is None  # still inheriting the OFF side

    resp = await client.get(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin())
    body = resp.json()
    assert body["reasoning_on_json"] == endpoint_on  # endpoint default, unchanged
    settings = body["models"][0]["settings"]
    assert settings["reasoning_on_json"] == override
    assert settings["reasoning_off_json"] is None

    # Clear the override — explicit null and plain omission both mean inherit.
    resp = await put_model(
        client, endpoint["id"], "m", context_length=8192, reasoning_on_json=None
    )
    assert resp.json()["reasoning_on_json"] is None
    resp = await put_model(client, endpoint["id"], "m", context_length=8192)
    assert resp.json()["reasoning_on_json"] is None


async def test_model_fragment_invalid_422(client: httpx.AsyncClient) -> None:
    endpoint = await create_endpoint(client)
    for bad in ('{"unterminated": ', "[]", '"a string"', "3", "true", ""):
        resp = await put_model(
            client, endpoint["id"], "m", context_length=8192, reasoning_on_json=bad
        )
        assert resp.status_code == 422, (bad, resp.status_code)
        resp = await put_model(
            client, endpoint["id"], "m", context_length=8192, reasoning_off_json=bad
        )
        assert resp.status_code == 422, (bad, resp.status_code)
    # '' is invalid JSON, NOT an inherit spelling — only null inherits.
    resp = await put_model(client, endpoint["id"], "m", context_length=8192, reasoning_on_json="")
    assert resp.status_code == 422


async def test_delete_endpoint_cascades_settings(
    client: httpx.AsyncClient, settings: Settings
) -> None:
    endpoint = await create_endpoint(client)
    for model in ("a", "b"):
        assert (
            await put_model(client, endpoint["id"], model, context_length=8192)
        ).status_code == 200

    resp = await client.delete(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin() | JSON)
    assert resp.status_code == 204

    db = await connect(db_path(settings.data_dir))
    try:
        cursor = await db.execute("SELECT COUNT(*) AS n FROM model_settings")
        row = await cursor.fetchone()
        assert row is not None and row["n"] == 0
    finally:
        await db.close()
