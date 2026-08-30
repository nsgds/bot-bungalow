"""Server-synced composer drafts: PUT/GET round-trip, clearing, ownership
scoping, the per-conversation composer_prefs riding the same PUT (M1.5), and
the server half of the rollback-to-draft contract (a failed send writes the
draft; a successful send clears it)."""

from typing import Any

import httpx
from conftest import as_user, seed_model
from fastapi import FastAPI

PREFS = {"reasoning": True, "streaming": False, "long_response": True}


async def start_conversation(client: httpx.AsyncClient, uid: str = "alice") -> str:
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model"},
        headers=as_user(uid),
    )
    assert response.status_code == 201
    return response.json()["id"]


async def put_draft(
    client: httpx.AsyncClient, conversation_id: str, draft: str | None, uid: str = "alice"
) -> httpx.Response:
    return await client.put(
        f"/api/conversations/{conversation_id}/draft",
        json={"draft": draft},
        headers=as_user(uid),
    )


async def get_draft(
    client: httpx.AsyncClient, conversation_id: str, uid: str = "alice"
) -> str | None:
    response = await client.get(
        f"/api/conversations/{conversation_id}", headers=as_user(uid)
    )
    assert response.status_code == 200
    return response.json()["draft"]


async def test_draft_roundtrip_and_clear(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation_id = await start_conversation(client)

    # A fresh conversation carries the detail fields in their idle state.
    response = await client.get(
        f"/api/conversations/{conversation_id}", headers=as_user("alice")
    )
    detail = response.json()
    assert detail["draft"] is None
    assert detail["composer_prefs"] is None
    assert detail["generating"] is False
    assert "generating_since" not in detail

    response = await put_draft(client, conversation_id, "half-typed thought")
    assert response.status_code == 200
    assert response.json() == {"draft": "half-typed thought", "composer_prefs": None}
    assert await get_draft(client, conversation_id) == "half-typed thought"

    # "" clears (the client contract), and so does null.
    response = await put_draft(client, conversation_id, "")
    assert response.json() == {"draft": None, "composer_prefs": None}
    assert await get_draft(client, conversation_id) is None

    await put_draft(client, conversation_id, "again")
    response = await put_draft(client, conversation_id, None)
    assert response.json() == {"draft": None, "composer_prefs": None}
    assert await get_draft(client, conversation_id) is None


async def test_draft_rejects_non_string(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation_id = await start_conversation(client)
    response = await client.put(
        f"/api/conversations/{conversation_id}/draft",
        json={"draft": 5},
        headers=as_user("alice"),
    )
    assert response.status_code == 422


async def put_payload(
    client: httpx.AsyncClient, conversation_id: str, payload: Any, uid: str = "alice"
) -> httpx.Response:
    return await client.put(
        f"/api/conversations/{conversation_id}/draft",
        json=payload,
        headers=as_user(uid),
    )


async def get_prefs(
    client: httpx.AsyncClient, conversation_id: str, uid: str = "alice"
) -> dict[str, Any] | None:
    response = await client.get(
        f"/api/conversations/{conversation_id}", headers=as_user(uid)
    )
    assert response.status_code == 200
    return response.json()["composer_prefs"]


async def test_composer_prefs_roundtrip(app: FastAPI, client: httpx.AsyncClient) -> None:
    """The per-conversation toggle memory rides the draft PUT and is restored
    on open; a draft-only save (prefs omitted or null) must never wipe it."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    assert await get_prefs(client, conversation_id) is None

    response = await put_payload(
        client, conversation_id, {"draft": "typing", "composer_prefs": PREFS}
    )
    assert response.status_code == 200
    assert response.json() == {"draft": "typing", "composer_prefs": PREFS}
    assert await get_prefs(client, conversation_id) == PREFS

    # Draft-only autosaves ride the same PUT; the stored prefs survive.
    response = await put_payload(client, conversation_id, {"draft": "more typing"})
    assert response.json() == {"draft": "more typing", "composer_prefs": PREFS}
    response = await put_payload(
        client, conversation_id, {"draft": None, "composer_prefs": None}
    )
    assert response.json() == {"draft": None, "composer_prefs": PREFS}
    assert await get_prefs(client, conversation_id) == PREFS

    flipped = {"reasoning": False, "streaming": True, "long_response": False}
    response = await put_payload(
        client, conversation_id, {"draft": "", "composer_prefs": flipped}
    )
    assert response.json() == {"draft": None, "composer_prefs": flipped}
    assert await get_prefs(client, conversation_id) == flipped


async def test_composer_prefs_validation(app: FastAPI, client: httpx.AsyncClient) -> None:
    """Exactly the three toggle keys, strict booleans, object shape — 422
    otherwise, and a rejected PUT stores nothing (draft included)."""
    await seed_model(app)
    conversation_id = await start_conversation(client)

    bad_prefs: list[Any] = [
        {"reasoning": True, "streaming": False},  # missing key
        {**PREFS, "extra": True},  # unknown key
        {"reasoning": 1, "streaming": False, "long_response": False},  # non-bool
        {"reasoning": "true", "streaming": False, "long_response": False},
        ["reasoning", "streaming", "long_response"],  # non-object
        "reasoning",
        True,
    ]
    for prefs in bad_prefs:
        response = await put_payload(
            client, conversation_id, {"draft": "x", "composer_prefs": prefs}
        )
        assert response.status_code == 422, f"accepted invalid prefs: {prefs!r}"

    assert await get_prefs(client, conversation_id) is None
    assert await get_draft(client, conversation_id) is None


async def test_composer_prefs_owner_scoped(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation_id = await start_conversation(client, uid="alice")
    await put_payload(client, conversation_id, {"draft": "d", "composer_prefs": PREFS})

    hostile = {"reasoning": False, "streaming": False, "long_response": False}
    response = await put_payload(
        client, conversation_id, {"draft": "hijack", "composer_prefs": hostile}, uid="bob"
    )
    assert response.status_code == 404

    assert await get_prefs(client, conversation_id) == PREFS
    assert await get_draft(client, conversation_id) == "d"


async def test_draft_is_owner_scoped(app: FastAPI, client: httpx.AsyncClient) -> None:
    """A foreign draft PUT is indistinguishable from a missing conversation:
    404, never 403, and the owner's draft survives untouched."""
    await seed_model(app)
    conversation_id = await start_conversation(client, uid="alice")
    await put_draft(client, conversation_id, "mine")

    response = await put_draft(client, conversation_id, "hijacked", uid="bob")
    assert response.status_code == 404
    response = await put_draft(client, "no-such-conversation", "ghost", uid="alice")
    assert response.status_code == 404

    assert await get_draft(client, conversation_id) == "mine"


async def test_failed_send_writes_draft_and_recovery_clears_it(
    app: FastAPI, client: httpx.AsyncClient, fake_openai
) -> None:
    """The server half of rollback-to-draft: the 502 carries the draft AND the
    draft column holds it, so another device picks the message up; the retry
    that succeeds clears it again."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.fail_status = 503

    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "will fail"},
        headers=as_user("alice"),
    )
    assert response.status_code == 502
    assert response.json()["draft"] == "will fail"
    assert await get_draft(client, conversation_id) == "will fail"

    fake_openai.fail_status = None
    fake_openai.script_stream(["recovered"])  # always-stream: sends are streamed upstream
    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "will fail"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201
    assert await get_draft(client, conversation_id) is None


async def test_successful_send_clears_preexisting_draft(
    app: FastAPI, client: httpx.AsyncClient, fake_openai
) -> None:
    await seed_model(app)
    conversation_id = await start_conversation(client)
    await put_draft(client, conversation_id, "typed on the phone")

    fake_openai.script_stream(["ok"])
    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "typed on the phone"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201
    assert await get_draft(client, conversation_id) is None
