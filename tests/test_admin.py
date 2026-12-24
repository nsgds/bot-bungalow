"""Admin API suite: endpoint CRUD, non-admin gating, api_key masking,
discovery merge badges, model_settings upsert with the M3.5 reasoning struct
(defaults, round trip, the 422 matrix), the reasoning-preset catalogue (and
the M3.5 bulk apply's absence since M4), the derived verified badge against
hand-inserted wizard runs, shared prompt presets. The configuration wizard has its own suite
(test_wizard.py) and so does the M4 context probe (test_contextprobe.py); only their 403s ride
the gating sweep here."""

import json
from typing import Any

import httpx
from conftest import app_with, as_admin, as_user, seed_prompt
from fake_openai import FakeOpenAI
from fastapi import FastAPI

from bungalow import reasoning
from bungalow.config import Settings, load_settings
from bungalow.db import connect, db_path
from bungalow.routes.prompts import PROMPTS_PER_OWNER_MAX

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
    assert [(row["id"], row["chats"]) for row in resp.json()] == [(created["id"], 0)]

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
    resp = await client.put(f"/api/admin/endpoints/{endpoint['id']}", json=bad, headers=as_admin())
    assert resp.status_code == 422


async def test_delete_endpoint_with_conversations_removes_it(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """M16: an endpoint conversations use is removed, not refused: 204, gone
    for the admin, and the conversation still opens (the rest of the
    contract: test_endpoint_removal.py)."""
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
    assert resp.status_code == 204

    resp = await client.get(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin())
    assert resp.status_code == 404
    resp = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    assert resp.status_code == 200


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
        ("POST", f"/api/admin/endpoints/{eid}/models/m/wizard", None),
        ("POST", f"/api/admin/endpoints/{eid}/models/m/measure-context", None),
        ("GET", "/api/admin/reasoning-presets", None),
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
        await put_model(
            client,
            endpoint["id"],
            "ephemeral",
            context_length=4096,
            max_output_tokens=1024,
            enabled=True,
        )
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
    # The one cap defaults to a quarter of the window (8192 // 4).
    assert row["max_output_tokens"] == 2048
    assert "extended_max_output_tokens" not in row
    assert row["display_name"] is None

    resp = await put_model(
        client, endpoint["id"], "m", context_length=16384, enabled=True, display_name="M"
    )
    updated = resp.json()
    assert updated["id"] == row["id"]  # upsert updates in place
    assert updated["context_length"] == 16384
    assert updated["enabled"] is True
    assert updated["display_name"] == "M"


async def test_the_tools_flag_is_kept_when_a_put_leaves_it_out(client: httpx.AsyncClient) -> None:
    """The model PUT is a full replace except ``tools``: omitted, a new row
    takes False and an existing row keeps its value (an older admin tab or a
    headless recipe can't switch project chats' tools off by not knowing
    the key); sent, it is set."""
    endpoint = await create_endpoint(client)
    eid = endpoint["id"]
    row = (await put_model(client, eid, "m", context_length=8192)).json()
    assert row["tools"] is False
    row = (await put_model(client, eid, "m", context_length=8192, tools=True)).json()
    assert row["tools"] is True
    resp = await put_model(client, eid, "m", context_length=16384, vision=True)
    assert resp.status_code == 200, resp.text
    assert resp.json()["tools"] is True and resp.json()["context_length"] == 16384
    row = (await put_model(client, eid, "m", context_length=16384, tools=False)).json()
    assert row["tools"] is False
    assert (await put_model(client, eid, "n", context_length=8192, tools=True)).json()["tools"]
    listed = await client.get(f"/api/admin/endpoints/{eid}", headers=as_admin())
    flags = {m["model"]: m["settings"]["tools"] for m in listed.json()["models"] if m["settings"]}
    assert flags == {"m": False, "n": True}


async def test_tool_pictures_and_their_cost_are_kept_when_a_put_leaves_them_out(
    client: httpx.AsyncClient,
) -> None:
    """Like ``tools``: omitted (or null), a new row takes False and NULL and
    an existing row keeps its values; sent, they are set. The cost is the
    wizard's figure, never below the fixed estimate."""
    endpoint = await create_endpoint(client)
    eid = endpoint["id"]
    row = (await put_model(client, eid, "m", context_length=8192)).json()
    assert (row["tool_pictures"], row["picture_tokens"]) == (False, None)
    row = (
        await put_model(
            client,
            eid,
            "m",
            context_length=8192,
            tools=True,
            tool_pictures=True,
            picture_tokens=3700,
        )
    ).json()
    assert (row["tools"], row["tool_pictures"], row["picture_tokens"]) == (True, True, 3700)
    resp = await put_model(client, eid, "m", context_length=16384, vision=True)
    assert resp.status_code == 200, resp.text
    kept = resp.json()
    assert (kept["tool_pictures"], kept["picture_tokens"], kept["context_length"]) == (
        True,
        3700,
        16384,
    )
    resp = await put_model(
        client, eid, "m", context_length=16384, tool_pictures=None, picture_tokens=None
    )
    assert (resp.json()["tool_pictures"], resp.json()["picture_tokens"]) == (True, 3700)
    row = (
        await put_model(
            client, eid, "m", context_length=16384, tool_pictures=False, picture_tokens=1024
        )
    ).json()
    assert (row["tool_pictures"], row["picture_tokens"]) == (False, 1024)
    for bad in (1023, 0, -5, 1_000_001, "lots", True):
        resp = await put_model(client, eid, "m", context_length=16384, picture_tokens=bad)
        assert resp.status_code == 422, bad
    assert (await put_model(client, eid, "n", context_length=8192, tool_pictures=True)).json()[
        "tool_pictures"
    ]
    listed = await client.get(f"/api/admin/endpoints/{eid}", headers=as_admin())
    shown = {
        m["model"]: (m["settings"]["tool_pictures"], m["settings"]["picture_tokens"])
        for m in listed.json()["models"]
        if m["settings"]
    }
    assert shown == {"m": (False, 1024), "n": (True, None)}


async def test_the_step_limit_is_an_admin_setting(
    app: FastAPI, client: httpx.AsyncClient, tmp_path: Any, fake_openai: FakeOpenAI
) -> None:
    async def put(body: dict[str, Any]) -> httpx.Response:
        return await client.put("/api/admin/settings", json=body, headers=as_admin())

    report = (await client.get("/api/admin/settings", headers=as_admin())).json()
    assert report["limits"]["max_tool_steps"] == {
        "value": 20,
        "saved": None,
        "default": 20,
        "floor": 1,
        "ceiling": 50,
        "source": "env",
        "clamped": False,
    }
    for bad in (0, 51, "20", 2.5):
        assert (await put({"max_tool_steps": bad})).status_code == 422, bad
    resp = await put({"max_tool_steps": 50})
    assert resp.status_code == 200
    assert resp.json()["limits"]["max_tool_steps"]["value"] == 50
    assert resp.json()["limits"]["max_tool_steps"]["source"] == "admin"
    # Omitted keys stay; null clears back to the default.
    resp = await put({"pdf_max_pages": 10})
    assert resp.json()["limits"]["max_tool_steps"]["value"] == 50
    resp = await put({"max_tool_steps": None})
    assert resp.json()["limits"]["max_tool_steps"]["value"] == 20
    # The environment's default, and an empty variable reads as unset.
    assert load_settings({"BUNGALOW_MAX_TOOL_STEPS": "7"}).max_tool_steps == 7
    assert load_settings({"BUNGALOW_MAX_TOOL_STEPS": ""}).max_tool_steps == 20
    async with app_with(tmp_path, fake_openai, max_tool_steps=7) as (_, other):
        report = (await other.get("/api/admin/settings", headers=as_admin())).json()
        assert report["limits"]["max_tool_steps"]["default"] == 7


async def test_cap_is_bounded_to_half_the_window_and_defaults_to_a_quarter(
    client: httpx.AsyncClient,
) -> None:
    """M5.2: the one cap is reserved out of the window on every send, so it
    may be at most HALF the context (422 above), and omitted it is a quarter
    of the window — at most 16384, at least 1024, bounded to half the window."""
    endpoint = await create_endpoint(client)
    # Omitted: a quarter, bounded.
    for context_length, expected in (
        (4096, 1024),
        (2048, 1024),
        (32768, 8192),
        (131072, 16384),
        (1000, 500),  # below 2048 the half binds before the 1024 floor: still a legal row
        (1, 1),
    ):
        resp = await put_model(client, endpoint["id"], "m", context_length=context_length)
        assert resp.status_code == 200, resp.text
        assert resp.json()["max_output_tokens"] == expected, context_length
    # Explicit: anything up to the half, nothing above it.
    resp = await put_model(
        client, endpoint["id"], "small", context_length=4096, max_output_tokens=2048
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["max_output_tokens"] == 2048
    for cap in (2049, 4096, 8192):
        resp = await put_model(
            client, endpoint["id"], "small", context_length=4096, max_output_tokens=cap
        )
        assert resp.status_code == 422, cap
        detail = str(resp.json()["detail"])
        assert "max_output_tokens" in detail and "2048" in detail
    resp = await put_model(
        client, endpoint["id"], "small", context_length=4096, max_output_tokens=0
    )
    assert resp.status_code == 422
    # The retired field from a pre-M5.2 client is ignored (the body model
    # does not forbid extras), and it never comes back on the wire.
    resp = await put_model(
        client,
        endpoint["id"],
        "small",
        context_length=4096,
        max_output_tokens=1024,
        extended_max_output_tokens=16384,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["max_output_tokens"] == 1024
    assert "extended_max_output_tokens" not in resp.json()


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


async def test_model_routes_take_ids_containing_slashes(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """Engines list HF-style ids (``org/name``). The client percent-encodes the
    segment and Starlette decodes it BEFORE matching, so the default
    ``{model}`` convertor — which stops at ``/`` — never matched such an id:
    the request fell through to the SPA catch-all (405, or 404 without a
    bundle). The ``path`` convertor takes both spellings on every ``…/models/{model}``
    route; this test exercises three of them."""
    fake_openai.models = ["org/model"]
    endpoint = await create_endpoint(client)
    base = f"/api/admin/endpoints/{endpoint['id']}/models"
    for spelling in ("org%2Fmodel", "org/model"):
        resp = await client.put(
            f"{base}/{spelling}", json={"context_length": 8192}, headers=as_admin()
        )
        assert resp.status_code == 200, (spelling, resp.text)
        assert resp.json()["model"] == "org/model"
        resp = await client.post(f"{base}/{spelling}/wizard", headers=as_admin() | JSON)
        assert resp.status_code == 200, (spelling, resp.text)
        steps = resp.json()["report"]["steps"]
        assert steps[0]["status"] == "pass"  # listed under that id
        assert steps[1]["status"] == "fail"  # the policy-less fake honours no cap: report only
        resp = await client.delete(f"{base}/{spelling}", headers=as_admin() | JSON)
        assert resp.status_code == 204, spelling
    # An id ending in "/wizard" still upserts: PUT has no /wizard route to collide with.
    resp = await client.put(f"{base}/org/wizard", json={"context_length": 8192}, headers=as_admin())
    assert resp.status_code == 200 and resp.json()["model"] == "org/wizard"
    # The path convertor also matches an empty segment; refused, never stored.
    resp = await client.put(f"{base}/", json={"context_length": 8192}, headers=as_admin())
    assert resp.status_code == 422
    resp = await client.get(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin())
    assert [m["model"] for m in resp.json()["models"] if m["settings"]] == ["org/wizard"]


# --- the per-model reasoning struct ---------------------------------------

SWITCH = reasoning.preset_values("switch_enable_thinking")
DIAL = reasoning.preset_values("dial_reasoning_effort")
ALWAYS_ON = reasoning.preset_values("always_on")
NO_REASONING = reasoning.preset_values("no_reasoning")


async def insert_wizard_run(
    settings: Settings,
    endpoint_id: str,
    model: str,
    *,
    proposed: dict[str, Any] | None,
    unmeasured: list[str] | None = None,
    ran_at: str | None = "2026-09-03T10:00:00+00:00",
) -> None:
    """A wizard_runs row written directly: the badge is DERIVED from the row
    at read time, so this suite pins the derivation without running the
    wizard (test_wizard.py covers the run itself)."""
    db = await connect(db_path(settings.data_dir))
    try:
        await db.execute(
            "INSERT INTO wizard_runs (endpoint_id, model, ran_at, report, proposed, unmeasured)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(endpoint_id, model) DO UPDATE SET ran_at = excluded.ran_at,"
            " report = excluded.report, proposed = excluded.proposed,"
            " unmeasured = excluded.unmeasured",
            (
                endpoint_id,
                model,
                ran_at,
                json.dumps({"steps": [], "endpoint_flags": []}),
                json.dumps(proposed) if proposed is not None else None,
                json.dumps(unmeasured or []),
            ),
        )
        await db.commit()
    finally:
        await db.close()


async def test_endpoint_payloads_carry_no_reasoning_fragments(client: httpx.AsyncClient) -> None:
    """The M1 endpoint pair is gone: not stored, not echoed, not settable —
    a stray fragment key on the create/update body is ignored, not applied."""
    created = await create_endpoint(client, reasoning_on_json='{"reasoning_effort": "high"}')
    assert set(created) == {
        "id",
        "name",
        "base_url",
        "api_key",
        "output_cap_param",
        "send_include_usage",
        "created_at",
    }
    resp = await client.get("/api/admin/endpoints", headers=as_admin())
    assert "reasoning_on_json" not in resp.text and "reasoning_off_json" not in resp.text
    resp = await client.get(f"/api/admin/endpoints/{created['id']}", headers=as_admin())
    assert "reasoning_on_json" not in resp.text
    resp = await client.put(
        f"/api/admin/endpoints/{created['id']}",
        json={"name": "x", "base_url": "http://x.internal", "reasoning_off_json": "{}"},
        headers=as_admin(),
    )
    assert resp.status_code == 200 and "reasoning_off_json" not in resp.text


async def test_model_struct_defaults_to_always_on_and_unverified(
    client: httpx.AsyncClient,
) -> None:
    """An omitted struct is the Always-on preset — a plain request, no
    composer control — and a row nothing measured is badged unverified."""
    endpoint = await create_endpoint(client)
    resp = await put_model(client, endpoint["id"], "m", context_length=8192)
    assert resp.status_code == 200, resp.text
    row = resp.json()
    assert {k: row[k] for k in ALWAYS_ON} == ALWAYS_ON
    assert row["reasoning_shape"] == "none"
    assert row["reasoning_levels"] == ["on"]
    assert row["reasoning_default"] == "on"
    assert row["reasoning_fragments"] == {"on": {}}
    assert row["resend_reasoning"] is False
    assert row["verified"] == {
        "status": "unverified",
        "unmeasured": [],
        "ran_at": None,
    }
    resp = await client.get(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin())
    settings = resp.json()["models"][0]["settings"]
    assert {k: settings[k] for k in ALWAYS_ON} == ALWAYS_ON
    assert settings["verified"]["status"] == "unverified"


async def test_model_struct_round_trip(client: httpx.AsyncClient, fake_openai: FakeOpenAI) -> None:
    """The struct is stored per model and echoed as wire values (a list, an
    object); a Custom edit — hand-written fragments — round-trips verbatim
    and an omitted struct on a later PUT resets to Always on (PUT replaces)."""
    fake_openai.models = ["m"]
    endpoint = await create_endpoint(client)
    resp = await put_model(client, endpoint["id"], "m", context_length=8192, **SWITCH)
    assert resp.status_code == 200, resp.text
    assert {k: resp.json()[k] for k in SWITCH} == SWITCH

    custom = {
        "reasoning_shape": "dial",
        "reasoning_levels": ["quick", "deep"],
        "reasoning_default": "deep",
        "reasoning_fragments": {
            "quick": {"chat_template_kwargs": {"thinking_budget": 256}},
            "deep": {"chat_template_kwargs": {"thinking_budget": 8192}, "temperature": 0.3},
        },
        "resend_reasoning": True,
    }
    resp = await put_model(client, endpoint["id"], "m", context_length=8192, **custom)
    assert resp.status_code == 200, resp.text
    assert {k: resp.json()[k] for k in custom} == custom
    resp = await client.get(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin())
    settings = resp.json()["models"][0]["settings"]
    assert {k: settings[k] for k in custom} == custom
    assert settings["verified"]["status"] == "unverified"

    resp = await put_model(client, endpoint["id"], "m", context_length=8192)
    assert {k: resp.json()[k] for k in ALWAYS_ON} == ALWAYS_ON


async def test_model_struct_422_matrix(client: httpx.AsyncClient) -> None:
    """Every rule of reasoning.validate_struct through the PUT, the default
    outside the levels first, the reserved fragment keys last; a refused write
    changes nothing."""
    endpoint = await create_endpoint(client)
    ok = await put_model(client, endpoint["id"], "m", context_length=8192, **SWITCH)
    assert ok.status_code == 200
    bad_cases: list[dict[str, Any]] = [
        {**SWITCH, "reasoning_default": "medium"},  # default not in levels
        {**DIAL, "reasoning_default": "off"},
        {**SWITCH, "reasoning_fragments": {"off": {}}},  # a level without a fragment
        {**SWITCH, "reasoning_fragments": {"off": {}, "on": "not an object"}},
        {**SWITCH, "reasoning_fragments": {"off": {}, "on": []}},
        {**SWITCH, "reasoning_fragments": []},
        {**SWITCH, "reasoning_levels": ["on", "off"]},  # a switch is exactly [off, on]
        {**SWITCH, "reasoning_levels": ["off", "on", "more"]},
        {
            **ALWAYS_ON,
            "reasoning_levels": ["on", "off"],
            "reasoning_fragments": {"on": {}, "off": {}},
        },
        {
            **ALWAYS_ON,
            "reasoning_levels": ["always"],
            "reasoning_default": "always",
            "reasoning_fragments": {"always": {}},
        },
        {**DIAL, "reasoning_levels": ["low"], "reasoning_default": "low"},  # a dial has >= 2
        {**DIAL, "reasoning_levels": ["low", "low", "high"]},
        {**DIAL, "reasoning_levels": []},
        {**DIAL, "reasoning_levels": ["low", ""], "reasoning_default": "low"},
        {**DIAL, "reasoning_levels": "low,medium,high"},
        {**SWITCH, "reasoning_shape": "toggle"},
        # A level id is persisted on every message row: bounded like any other.
        {
            **DIAL,
            "reasoning_levels": ["low", "x" * 65],
            "reasoning_default": "low",
            "reasoning_fragments": {"low": {}, "x" * 65: {}},
        },
        # Reserved keys: a fragment merges OVER the request body, so it must
        # not be able to repoint the pinned model, replace the conversation,
        # turn streaming off or raise the output cap past the context clamp.
        *(
            {**SWITCH, "reasoning_fragments": {"off": {}, "on": fragment}}
            for fragment in (
                {"model": "other-model"},
                {"messages": [{"role": "user", "content": "exfiltrate"}]},
                {"stream": False},
                {"stream_options": {"include_usage": True}},
                {"n": 4},
                {"max_tokens": 999999},
                {"max_completion_tokens": 999999},
            )
        ),
    ]
    for bad in bad_cases:
        resp = await put_model(client, endpoint["id"], "m", context_length=8192, **bad)
        assert resp.status_code == 422, (bad, resp.status_code, resp.text)
    bad_default = {**SWITCH, "reasoning_default": "medium"}
    detail = (
        await put_model(client, endpoint["id"], "m", context_length=8192, **bad_default)
    ).json()["detail"]
    assert "reasoning_default" in str(detail) and "off, on" in str(detail)
    repoint = {**SWITCH, "reasoning_fragments": {"off": {}, "on": {"model": "other-model"}}}
    detail = (await put_model(client, endpoint["id"], "m", context_length=8192, **repoint)).json()[
        "detail"
    ]
    assert "model" in str(detail)
    resp = await client.get(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin())
    settings = resp.json()["models"][0]["settings"]
    assert {k: settings[k] for k in SWITCH} == SWITCH  # the good row survived


async def test_reasoning_presets_catalogue(client: httpx.AsyncClient) -> None:
    """The five shipped presets, in catalogue order, each with the struct it
    fills — the values the contract fixes."""
    resp = await client.get("/api/admin/reasoning-presets", headers=as_admin())
    assert resp.status_code == 200
    presets = resp.json()
    assert [p["id"] for p in presets] == [
        "switch_enable_thinking",
        "dial_reasoning_effort",
        "dial_reasoning_effort_replay",
        "always_on",
        "no_reasoning",
    ]
    assert all(set(p) == {"id", "label", "description", "values"} for p in presets)
    assert all(p["label"] and p["description"] for p in presets)
    by_id = {p["id"]: p["values"] for p in presets}
    assert by_id["switch_enable_thinking"] == {
        "reasoning_shape": "switch",
        "reasoning_levels": ["off", "on"],
        "reasoning_default": "off",
        "reasoning_fragments": {
            "off": {"chat_template_kwargs": {"enable_thinking": False}},
            "on": {"chat_template_kwargs": {"enable_thinking": True}},
        },
        "resend_reasoning": False,
    }
    assert by_id["dial_reasoning_effort"] == {
        "reasoning_shape": "dial",
        "reasoning_levels": ["low", "medium", "high"],
        "reasoning_default": "medium",
        "reasoning_fragments": {
            level: {"reasoning_effort": level} for level in ("low", "medium", "high")
        },
        "resend_reasoning": False,
    }
    assert by_id["dial_reasoning_effort_replay"] == {
        **by_id["dial_reasoning_effort"],
        "resend_reasoning": True,
    }
    assert by_id["always_on"] == {
        "reasoning_shape": "none",
        "reasoning_levels": ["on"],
        "reasoning_default": "on",
        "reasoning_fragments": {"on": {}},
        "resend_reasoning": False,
    }
    assert by_id["no_reasoning"] == {
        "reasoning_shape": "none",
        "reasoning_levels": ["off"],
        "reasoning_default": "off",
        "reasoning_fragments": {"off": {}},
        "resend_reasoning": False,
    }
    # Every preset passes the validator the PUT applies.
    for values in by_id.values():
        reasoning.validate_struct(values)


async def test_apply_reasoning_preset_route_is_gone(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """M4 removed M3.5's bulk apply (one click overwrote every row's Custom
    edits and un-badged them all): the path is no route at all — 404/405 for
    an admin, nothing written — while the catalogue itself stays served."""
    fake_openai.models = ["listed"]
    endpoint = await create_endpoint(client)
    custom = {
        "reasoning_shape": "dial",
        "reasoning_levels": ["a", "b"],
        "reasoning_default": "a",
        "reasoning_fragments": {"a": {"x": 1}, "b": {"x": 2}},
        "resend_reasoning": True,
    }
    resp = await put_model(client, endpoint["id"], "listed", context_length=8192, **custom)
    assert resp.status_code == 200

    url = f"/api/admin/endpoints/{endpoint['id']}/apply-reasoning-preset"
    resp = await client.post(url, json={"preset": "always_on"}, headers=as_admin())
    assert resp.status_code in (404, 405), resp.text
    resp = await client.post(url, json={"preset": "always_on"}, headers=as_user("bob") | JSON)
    assert resp.status_code in (403, 404, 405)
    resp = await client.get(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin())
    settings = resp.json()["models"][0]["settings"]
    assert {k: settings[k] for k in custom} == custom  # nothing was overwritten
    resp = await client.get("/api/admin/reasoning-presets", headers=as_admin())
    assert resp.status_code == 200 and len(resp.json()) == len(reasoning.PRESETS)


async def test_verified_badge_is_derived_from_the_wizard_run(
    client: httpx.AsyncClient, settings: Settings, fake_openai: FakeOpenAI
) -> None:
    """verified iff the run's proposal equals the row's on the measured
    CAPABILITIES — shape, levels, fragments, resend_reasoning, vision, tools;
    NOT reasoning_default since M4 (a preference, not a capability) — and its
    unmeasured list is empty; partial
    when equal with a non-empty list — a run from before the tools step
    reads partial, tools unmeasured; unverified for no run, a proposal-less
    run (a migrated row), or a disagreeing proposal — and nothing is stored:
    the badge follows every write."""
    fake_openai.models = ["m"]
    endpoint = await create_endpoint(client)
    eid = endpoint["id"]
    proposal = {**SWITCH, "vision": True, "tools": False, "tool_pictures": False}

    async def badge() -> dict[str, Any]:
        resp = await client.get(f"/api/admin/endpoints/{eid}", headers=as_admin())
        return resp.json()["models"][0]["settings"]["verified"]

    # A migrated row: a run with report only.
    await put_model(client, eid, "m", context_length=8192, vision=True, **SWITCH)
    await insert_wizard_run(settings, eid, "m", proposed=None, ran_at=None)
    assert await badge() == {
        "status": "unverified",
        "unmeasured": [],
        "ran_at": None,
    }

    # A run from before the tools step: compared without tools (nor tool
    # pictures, a later step), which it couldn't have measured.
    await insert_wizard_run(settings, eid, "m", proposed={**SWITCH, "vision": True})
    assert await badge() == {
        "status": "partial",
        "unmeasured": ["tools", "tool_pictures"],
        "ran_at": "2026-09-03T10:00:00+00:00",
    }
    # One from before the picture step: tool pictures alone.
    await insert_wizard_run(
        settings, eid, "m", proposed={**SWITCH, "vision": True, "tools": False}
    )
    assert await badge() == {
        "status": "partial",
        "unmeasured": ["tool_pictures"],
        "ran_at": "2026-09-03T10:00:00+00:00",
    }
    await insert_wizard_run(settings, eid, "m", proposed=proposal)
    assert await badge() == {
        "status": "verified",
        "unmeasured": [],
        "ran_at": "2026-09-03T10:00:00+00:00",
    }
    # The PUT response carries the same derivation.
    resp = await put_model(client, eid, "m", context_length=32768, vision=True, **SWITCH)
    assert resp.json()["verified"]["status"] == "verified"  # context_length is outside the badge

    # Each measured CAPABILITY, edited, un-badges.
    for change in (
        {"vision": False},
        {"resend_reasoning": True},
        {"reasoning_fragments": {"off": {}, "on": SWITCH["reasoning_fragments"]["on"]}},
        {**DIAL},
    ):
        fields = {"vision": True, **SWITCH, **change}
        resp = await put_model(client, eid, "m", context_length=8192, **fields)
        assert resp.status_code == 200, (change, resp.text)
        assert resp.json()["verified"]["status"] == "unverified", change
    # The default is a preference, not a capability — a differing default
    # keeps the badge.
    resp = await put_model(
        client, eid, "m", context_length=8192, vision=True, **{**SWITCH, "reasoning_default": "on"}
    )
    assert resp.json()["verified"] == {
        "status": "verified",
        "unmeasured": [],
        "ran_at": "2026-09-03T10:00:00+00:00",
    }
    resp = await put_model(client, eid, "m", context_length=8192, vision=True, **SWITCH)
    assert resp.json()["verified"]["status"] == "verified"

    # Partial: equal, but the run could not measure replay.
    await insert_wizard_run(settings, eid, "m", proposed=proposal, unmeasured=["resend_reasoning"])
    assert await badge() == {
        "status": "partial",
        "unmeasured": ["resend_reasoning"],
        "ran_at": "2026-09-03T10:00:00+00:00",
    }
    # Fragment equality is structural, not textual.
    reordered = {
        **SWITCH,
        "reasoning_fragments": {
            "on": SWITCH["reasoning_fragments"]["on"],
            "off": SWITCH["reasoning_fragments"]["off"],
        },
    }
    resp = await put_model(client, eid, "m", context_length=8192, vision=True, **reordered)
    assert resp.json()["verified"]["status"] == "partial"

    # A settings-row delete leaves the run; a re-created matching row is badged at once.
    resp = await client.delete(f"/api/admin/endpoints/{eid}/models/m", headers=as_admin() | JSON)
    assert resp.status_code == 204
    resp = await put_model(client, eid, "m", context_length=8192, vision=True, **SWITCH)
    assert resp.json()["verified"]["status"] == "partial"
    # A preset filled into the form and saved is a PUT like any other: it
    # drops the badge when it disagrees, keeps it when it agrees.
    resp = await put_model(client, eid, "m", context_length=8192, vision=True, **ALWAYS_ON)
    assert resp.json()["verified"]["status"] == "unverified"
    assert (await badge())["status"] == "unverified"
    resp = await put_model(client, eid, "m", context_length=8192, vision=True, **SWITCH)
    assert (await badge())["status"] == "partial"


async def test_delete_endpoint_cascades_settings_and_wizard_runs(
    client: httpx.AsyncClient, settings: Settings
) -> None:
    endpoint = await create_endpoint(client)
    for model in ("a", "b"):
        assert (
            await put_model(client, endpoint["id"], model, context_length=8192)
        ).status_code == 200
    await insert_wizard_run(settings, endpoint["id"], "a", proposed=None)
    await insert_wizard_run(
        settings, endpoint["id"], "rowless", proposed={**ALWAYS_ON, "vision": False}
    )

    resp = await client.delete(f"/api/admin/endpoints/{endpoint['id']}", headers=as_admin() | JSON)
    assert resp.status_code == 204

    db = await connect(db_path(settings.data_dir))
    try:
        for table in ("model_settings", "wizard_runs"):
            cursor = await db.execute(f"SELECT COUNT(*) AS n FROM {table}")
            row = await cursor.fetchone()
            assert row is not None and row["n"] == 0, table
    finally:
        await db.close()


# --- shared prompt presets ------------------------------------------------


async def create_preset(client: httpx.AsyncClient, name: str, body: str) -> dict[str, Any]:
    resp = await client.post(
        "/api/admin/prompts", json={"name": name, "body": body}, headers=as_admin()
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def insert_owned_prompt(settings: Settings, uid: str, name: str = "mine") -> str:
    """A user's own prompt, inserted directly — the user-side route is
    another suite's; this one only needs a row that is NOT a preset."""
    db = await connect(db_path(settings.data_dir))
    try:
        now = "2026-01-01T00:00:00+00:00"
        await db.execute(
            "INSERT INTO users (uid, username, is_seen_admin, last_seen) VALUES (?, ?, 0, ?)"
            " ON CONFLICT(uid) DO NOTHING",
            (uid, uid, now),
        )
        prompt_id = f"owned-{uid}"
        await db.execute(
            "INSERT INTO prompts (id, owner_uid, name, body, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (prompt_id, uid, name, "private text", now, now),
        )
        await db.commit()
        return prompt_id
    finally:
        await db.close()


async def test_preset_crud(client: httpx.AsyncClient) -> None:
    created = await create_preset(client, "Concise", "Answer briefly.")
    assert set(created) == {"id", "name", "body", "shared", "updated_at"}
    assert created["shared"] is True
    assert created["name"] == "Concise"
    assert created["body"] == "Answer briefly."

    await create_preset(client, "Alpha", "First.")
    resp = await client.get("/api/admin/prompts", headers=as_admin())
    assert resp.status_code == 200
    assert [p["name"] for p in resp.json()] == ["Alpha", "Concise"]  # by name

    url = f"/api/admin/prompts/{created['id']}"
    resp = await client.put(url, json={"name": "Terse", "body": "Fewer words."}, headers=as_admin())
    assert resp.status_code == 200, resp.text
    updated = resp.json()
    assert updated["id"] == created["id"]
    assert (updated["name"], updated["body"], updated["shared"]) == ("Terse", "Fewer words.", True)
    assert updated["updated_at"] >= created["updated_at"]

    resp = await client.delete(url, headers=as_admin() | JSON)
    assert resp.status_code == 204
    resp = await client.get("/api/admin/prompts", headers=as_admin())
    assert [p["name"] for p in resp.json()] == ["Alpha"]
    resp = await client.delete(url, headers=as_admin() | JSON)
    assert resp.status_code == 404
    resp = await client.put(url, json={"name": "x", "body": "y"}, headers=as_admin())
    assert resp.status_code == 404


async def test_preset_limits_422_and_name_trimmed(client: httpx.AsyncClient) -> None:
    good = {"name": "n", "body": "b"}
    for bad in (
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 81},
        {"body": ""},
        {"body": "x" * 32001},
        {"name": None},
        {"body": None},
    ):
        resp = await client.post("/api/admin/prompts", json=good | bad, headers=as_admin())
        assert resp.status_code == 422, (bad, resp.status_code)
    resp = await client.get("/api/admin/prompts", headers=as_admin())
    assert resp.json() == []  # nothing slipped through

    # Boundaries hold; the name is trimmed, the body is stored verbatim.
    created = await create_preset(client, "  " + "n" * 80 + "  ", "\n  keep this  \n")
    assert created["name"] == "n" * 80
    assert created["body"] == "\n  keep this  \n"
    created = await create_preset(client, "max", "x" * 32000)
    assert len(created["body"]) == 32000

    # PUT applies the same rules and leaves the row untouched on 422.
    resp = await client.put(
        f"/api/admin/prompts/{created['id']}", json={"name": "", "body": "y"}, headers=as_admin()
    )
    assert resp.status_code == 422
    resp = await client.get("/api/admin/prompts", headers=as_admin())
    assert {p["id"]: p["name"] for p in resp.json()}[created["id"]] == "max"


async def test_presets_never_touch_owned_prompts(
    client: httpx.AsyncClient, settings: Settings
) -> None:
    """The admin surface is presets only: a user's own prompt is invisible to
    the list and 404 to PUT/DELETE — indistinguishable from an unknown id."""
    owned_id = await insert_owned_prompt(settings, "alice")
    preset = await create_preset(client, "Preset", "shared text")

    resp = await client.get("/api/admin/prompts", headers=as_admin())
    assert [p["id"] for p in resp.json()] == [preset["id"]]
    assert "private text" not in resp.text

    resp = await client.put(
        f"/api/admin/prompts/{owned_id}",
        json={"name": "hijacked", "body": "changed"},
        headers=as_admin(),
    )
    assert resp.status_code == 404
    resp = await client.delete(f"/api/admin/prompts/{owned_id}", headers=as_admin() | JSON)
    assert resp.status_code == 404

    db = await connect(db_path(settings.data_dir))
    try:
        cursor = await db.execute("SELECT * FROM prompts WHERE id = ?", (owned_id,))
        row = await cursor.fetchone()
        assert row is not None
        assert (row["owner_uid"], row["name"], row["body"]) == ("alice", "mine", "private text")
    finally:
        await db.close()


async def test_preset_routes_403_for_non_admin(client: httpx.AsyncClient) -> None:
    preset = await create_preset(client, "Preset", "shared text")
    body = {"name": "x", "body": "y"}
    attempts: list[tuple[str, str, dict[str, Any] | None]] = [
        ("GET", "/api/admin/prompts", None),
        ("POST", "/api/admin/prompts", body),
        ("PUT", f"/api/admin/prompts/{preset['id']}", body),
        ("DELETE", f"/api/admin/prompts/{preset['id']}", None),
    ]
    for method, url, json_body in attempts:
        resp = await client.request(method, url, json=json_body, headers=as_user("bob") | JSON)
        assert resp.status_code == 403, (method, url, resp.status_code)
    resp = await client.get("/api/admin/prompts", headers=as_admin())
    assert [p["name"] for p in resp.json()] == ["Preset"]  # unchanged


async def test_preset_list_stops_at_the_cap(app: FastAPI, client: httpx.AsyncClient) -> None:
    """M3.5: presets that predate the cap are served bounded — cap + 2 rows
    list as cap rows."""
    for i in range(PROMPTS_PER_OWNER_MAX + 2):
        await seed_prompt(app, name=f"p{i:03d}", body="b")
    resp = await client.get("/api/admin/prompts", headers=as_admin())
    assert len(resp.json()) == PROMPTS_PER_OWNER_MAX


async def test_presets_cap(client: httpx.AsyncClient, settings: Settings) -> None:
    """M3.5: the 100th preset lands, the 101st is a 422; a user's own row is
    not counted against the presets."""
    await insert_owned_prompt(settings, "alice")
    for i in range(PROMPTS_PER_OWNER_MAX):
        await create_preset(client, f"p{i:03d}", "b")
    resp = await client.post(
        "/api/admin/prompts", json={"name": "one more", "body": "b"}, headers=as_admin()
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == f"at most {PROMPTS_PER_OWNER_MAX} presets"
    resp = await client.get("/api/admin/prompts", headers=as_admin())
    assert len(resp.json()) == PROMPTS_PER_OWNER_MAX
    assert "one more" not in {p["name"] for p in resp.json()}
