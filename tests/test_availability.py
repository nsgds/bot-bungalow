"""Availability state-transition suite: all three banner reasons, disabled
winning over listed, recovery, and the pre-send 409 gate.

The exception-contract and fake-endpoint guards stay at the top.
"""

from uuid import uuid4

import httpx
import pytest
from conftest import as_admin, as_user, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI

from bungalow.db import connect, db_path
from bungalow.upstream import UpstreamRejected, UpstreamUnreachable


async def _exec(app: FastAPI, sql: str, *params: object) -> None:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(sql, params)
        await db.commit()
    finally:
        await db.close()


async def set_enabled(app: FastAPI, enabled: bool, model: str = "test-model") -> None:
    await _exec(
        app, "UPDATE model_settings SET enabled = ? WHERE model = ?", 1 if enabled else 0, model
    )


async def make_conversation(client: httpx.AsyncClient, uid: str = "alice") -> str:
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model"},
        headers=as_user(uid),
    )
    assert response.status_code == 201
    return response.json()["id"]


async def availability(client: httpx.AsyncClient, conversation_id: str, uid: str = "alice") -> dict:
    response = await client.get(
        f"/api/conversations/{conversation_id}/availability", headers=as_user(uid)
    )
    assert response.status_code == 200
    return response.json()


# --- upstream/fake contract guards -------------------------------------------


def test_upstream_rejected_carries_status_and_scrubbed_detail() -> None:
    err = UpstreamRejected(503, "Service Unavailable")
    assert err.status == 503
    assert err.detail == "Service Unavailable"
    assert isinstance(err, Exception)
    assert not isinstance(err, UpstreamUnreachable)


async def test_fake_endpoint_down_raises_connect_error(fake_openai: FakeOpenAI) -> None:
    fake_openai.down = True
    async with httpx.AsyncClient(transport=fake_openai.transport, base_url="http://fake") as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("/v1/models")


async def test_fake_endpoint_scripted_failure_status(fake_openai: FakeOpenAI) -> None:
    fake_openai.fail_status = 404
    async with httpx.AsyncClient(transport=fake_openai.transport, base_url="http://fake") as client:
        response = await client.post("/v1/chat/completions", json={"messages": []})
        assert response.status_code == 404
        # /v1/models still answers: model-gone and endpoint-down are distinct states.
        listing = await client.get("/v1/models")
        assert listing.status_code == 200
        assert [m["id"] for m in listing.json()["data"]] == ["test-model"]


# --- the three reasons -------------------------------------------------------


async def test_available_when_enabled_and_listed(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    assert await availability(client, conversation_id) == {"available": True, "reason": None}


async def test_reason_model_disabled(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    await set_enabled(app, False)
    assert await availability(client, conversation_id) == {
        "available": False,
        "reason": "model_disabled",
    }


async def test_deleted_settings_row_reads_as_disabled(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    await _exec(app, "DELETE FROM model_settings WHERE model = ?", "test-model")
    assert await availability(client, conversation_id) == {
        "available": False,
        "reason": "model_disabled",
    }


async def test_disabled_wins_over_listing_and_skips_the_probe(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    await set_enabled(app, False)
    fake_openai.down = True

    probes_before = len(fake_openai.requests)
    assert (await availability(client, conversation_id))["reason"] == "model_disabled"
    assert len(fake_openai.requests) == probes_before


async def test_reason_endpoint_unreachable(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    fake_openai.down = True
    assert await availability(client, conversation_id) == {
        "available": False,
        "reason": "endpoint_unreachable",
    }


async def test_reason_model_not_listed(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    fake_openai.models.remove("test-model")
    assert await availability(client, conversation_id) == {
        "available": False,
        "reason": "model_not_listed",
    }


# --- recovery ----------------------------------------------------------------


async def test_recovery_transitions(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)

    fake_openai.down = True
    assert (await availability(client, conversation_id))["reason"] == "endpoint_unreachable"
    fake_openai.down = False
    assert (await availability(client, conversation_id))["available"] is True

    fake_openai.models.remove("test-model")
    assert (await availability(client, conversation_id))["reason"] == "model_not_listed"
    fake_openai.models.append("test-model")
    assert (await availability(client, conversation_id))["available"] is True

    await set_enabled(app, False)
    assert (await availability(client, conversation_id))["reason"] == "model_disabled"
    await set_enabled(app, True)
    assert (await availability(client, conversation_id))["available"] is True


# --- the picker (/api/models) ------------------------------------------------


async def test_picker_lists_enabled_models_only(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    await _exec(
        app,
        "INSERT INTO model_settings (id, endpoint_id, model, enabled, context_length)"
        " VALUES (?, 'ep-1', 'hidden-model', 0, 8192)",
        uuid4().hex,
    )
    response = await client.get("/api/models", headers=as_user("alice"))
    assert response.status_code == 200
    assert response.json() == [
        {
            "endpoint_id": "ep-1",
            "endpoint_name": "Test endpoint",
            "model": "test-model",
            "display_name": "test-model",  # falls back to the model id
            "vision": False,
            "live": True,
        }
    ]


async def test_picker_display_name_and_vision_come_from_settings(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    await _exec(
        app,
        "UPDATE model_settings SET display_name = 'Friendly', vision = 1 WHERE model = ?",
        "test-model",
    )
    response = await client.get("/api/models", headers=as_user("alice"))
    entry = response.json()[0]
    assert entry["display_name"] == "Friendly"
    assert entry["vision"] is True


async def test_picker_marks_down_endpoint_models_not_live(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    fake_openai.down = True
    response = await client.get("/api/models", headers=as_user("alice"))
    assert response.status_code == 200  # shown greyed, never an error
    assert [(m["model"], m["live"]) for m in response.json()] == [("test-model", False)]


async def test_picker_marks_unlisted_model_not_live(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    fake_openai.models.remove("test-model")
    response = await client.get("/api/models", headers=as_user("alice"))
    assert [(m["model"], m["live"]) for m in response.json()] == [("test-model", False)]


async def test_unparseable_base_url_row_degrades_not_500(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """A stored endpoint row with a base_url httpx cannot parse (predating the
    write-time validator) must degrade exactly like a down endpoint — one bad
    row must never 500 the whole picker or the admin merge."""
    await seed_model(app)
    await seed_model(app, endpoint_id="ep-bad", model="bad-model", base_url="http://[::1")

    response = await client.get("/api/models", headers=as_user("alice"))
    assert response.status_code == 200
    assert {(m["model"], m["live"]) for m in response.json()} == {
        ("test-model", True),
        ("bad-model", False),
    }

    response = await client.get("/api/admin/endpoints/ep-bad", headers=as_admin())
    assert response.status_code == 200
    assert response.json()["reachable"] is False


# --- the pre-send gate -------------------------------------------------------


async def test_send_is_409_when_disabled(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    await set_enabled(app, False)

    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "hello?"},
        headers=as_user("alice"),
    )
    assert response.status_code == 409
    assert response.json()["detail"]["reason"] == "model_disabled"

    await set_enabled(app, True)
    response = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    assert response.json()["messages"] == []  # nothing persisted by the refusal


async def test_send_is_409_when_endpoint_down_then_recovers(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    fake_openai.down = True

    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "hello?"},
        headers=as_user("alice"),
    )
    assert response.status_code == 409
    assert response.json()["detail"]["reason"] == "endpoint_unreachable"

    fake_openai.down = False
    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "hello?"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201
