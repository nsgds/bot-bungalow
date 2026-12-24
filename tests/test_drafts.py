"""Server-synced composer drafts: PUT/GET round-trip, clearing, ownership
scoping, the per-conversation composer_prefs riding the same PUT (M1.5;
reshaped in M3.5 to ``{reasoning_level?, streaming, long_response}`` and in M5.2
to ``{reasoning_level?, streaming}``), and
the server half of the rollback-to-draft contract (a failed send writes the
draft; a successful send clears it)."""

from typing import Any

import httpx
import pytest
from conftest import as_user, seed_model
from fastapi import FastAPI

from bungalow.routes import conversations
from bungalow.routes.conversations import DRAFT_MAX_CHARS

PREFS = {"reasoning_level": "on", "streaming": False}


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
    response = await client.get(f"/api/conversations/{conversation_id}", headers=as_user(uid))
    assert response.status_code == 200
    return response.json()["draft"]


async def test_draft_roundtrip_and_clear(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation_id = await start_conversation(client)

    # A fresh conversation carries the detail fields in their idle state.
    response = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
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


async def test_draft_length_bound(app: FastAPI, client: httpx.AsyncClient) -> None:
    """M3.5: DRAFT_MAX_CHARS lands, one more is a 422 that leaves the stored
    draft untouched."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    longest = "x" * DRAFT_MAX_CHARS
    assert (await put_draft(client, conversation_id, longest)).status_code == 200
    assert await get_draft(client, conversation_id) == longest
    response = await put_draft(client, conversation_id, longest + "x")
    assert response.status_code == 422
    assert f"at most {DRAFT_MAX_CHARS} characters" in response.json()["detail"][0]["msg"]
    assert await get_draft(client, conversation_id) == longest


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
    response = await client.get(f"/api/conversations/{conversation_id}", headers=as_user(uid))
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
    response = await put_payload(client, conversation_id, {"draft": None, "composer_prefs": None})
    assert response.json() == {"draft": None, "composer_prefs": PREFS}
    assert await get_prefs(client, conversation_id) == PREFS

    flipped = {"reasoning_level": "off", "streaming": True}
    response = await put_payload(client, conversation_id, {"draft": "", "composer_prefs": flipped})
    assert response.json() == {"draft": None, "composer_prefs": flipped}
    assert await get_prefs(client, conversation_id) == flipped

    # Reasoning_level is optional and nullable ("use the row's default");
    # the stored object always carries the key, null when it was omitted.
    for sent in (
        {"streaming": True},
        {"reasoning_level": None, "streaming": True},
    ):
        response = await put_payload(client, conversation_id, {"draft": "", "composer_prefs": sent})
        assert response.status_code == 200
        stored = {"reasoning_level": None, "streaming": True}
        assert response.json() == {"draft": None, "composer_prefs": stored}
        assert await get_prefs(client, conversation_id) == stored
    # A pre-M5.2 client's (or a stored object's) long_response is
    # tolerated — a strict bool, ignored — never a 422 on an old draft.
    response = await put_payload(
        client,
        conversation_id,
        {"draft": "", "composer_prefs": {"streaming": True, "long_response": True}},
    )
    assert response.status_code == 200


async def test_composer_prefs_validation(app: FastAPI, client: httpx.AsyncClient) -> None:
    """``streaming`` required as a strict boolean, ``reasoning_level`` a
    bounded string or null when present, a retired ``long_response`` tolerated
    but not stored, object shape, nothing else — 422
    otherwise, and a rejected PUT stores nothing (draft included)."""
    await seed_model(app)
    conversation_id = await start_conversation(client)

    bad_prefs: list[Any] = [
        {"reasoning_level": "on"},  # missing key
        {**PREFS, "extra": True},  # unknown key
        {"reasoning": True, "streaming": False},  # the M1 key
        {"reasoning_level": "on", "streaming": 1},  # non-bool
        {"reasoning_level": "on", "streaming": "true"},
        {
            "reasoning_level": "on",
            "streaming": True,
            "long_response": "yes",
        },  # M5.2: tolerated, still strict
        {"reasoning_level": True, "streaming": False},  # non-string
        {"reasoning_level": 1, "streaming": False},
        {"reasoning_level": "x" * 65, "streaming": False},  # too long
        ["reasoning_level", "streaming"],  # non-object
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

    hostile = {"reasoning_level": "off", "streaming": False}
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


async def test_a_send_leaves_another_devices_longer_draft(
    app: FastAPI, client: httpx.AsyncClient, fake_openai
) -> None:
    """Device 1 typed a long draft; device 2 sends "eta": the clear keeps
    device 1's text. Control: a stored "et" (this send's own stale autosave,
    a prefix of the text) clears."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    await put_draft(client, conversation_id, "a long draft typed on the laptop")
    fake_openai.script_stream(["ok"])
    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "eta"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201
    assert await get_draft(client, conversation_id) == "a long draft typed on the laptop"

    await put_draft(client, conversation_id, " et\n")
    fake_openai.script_stream(["ok"])
    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "eta"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201
    assert await get_draft(client, conversation_id) is None


# --- `seen`: another device's draft is never written over ---------------------


async def save(client: httpx.AsyncClient, cid: str, draft: str | None, **body: Any) -> Any:
    response = await client.put(
        f"/api/conversations/{cid}/draft", json={"draft": draft, **body}, headers=as_user("alice")
    )
    return response.status_code, response.json().get("detail")


def changed(draft: str | None) -> tuple[int, dict[str, Any]]:
    return 409, {"error": "draft_changed", "draft": draft}


async def test_a_draft_saved_elsewhere_is_not_written_over(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    cid = await start_conversation(client)
    assert (await save(client, cid, "start", seen=""))[0] == 200
    assert (await save(client, cid, "start, and much more", seen="start"))[0] == 200
    # The other page still shows "start".
    stale = await save(client, cid, "start.", seen="start", composer_prefs=PREFS)
    assert stale == changed("start, and much more")
    detail = (await client.get(f"/api/conversations/{cid}", headers=as_user("alice"))).json()
    assert (detail["draft"], detail["composer_prefs"]) == ("start, and much more", None)
    assert detail["draft_max_chars"] == DRAFT_MAX_CHARS
    # The same text again is no conflict: a repeat of a save that did arrive.
    assert (await save(client, cid, "start, and much more", seen="start"))[0] == 200
    # Cleared there: this page's text isn't written, and it is told so.
    assert (await save(client, cid, None, seen="start, and much more"))[0] == 200
    assert await save(client, cid, "start.", seen="start") == changed(None)
    # Without `seen`, the last writer wins, as ever.
    assert (await save(client, cid, "a script's"))[0] == 200
    assert (await save(client, cid, "a script's, again"))[0] == 200


async def test_a_draft_written_between_the_look_and_the_save_survives(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app)
    cid = await start_conversation(client)
    await save(client, cid, "mine", seen="")
    real, came = conversations.usable_conversation, []

    async def racing(conversation_id: str, identity: Any, db: Any, **kwargs: Any) -> Any:
        row = await real(conversation_id, identity, db, **kwargs)
        if not came:
            came.append(True)
            await db.execute(
                "UPDATE conversations SET draft = 'put back by a send' WHERE id = ?", (cid,)
            )
            await db.commit()
        return row

    monkeypatch.setattr(conversations, "usable_conversation", racing)
    assert await save(client, cid, "mine, longer", seen="mine") == changed("put back by a send")
    assert await get_draft(client, cid) == "put back by a send"


async def test_the_draft_alone_can_be_read(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    cid = await start_conversation(client)
    url = f"/api/conversations/{cid}/draft"
    assert (await client.get(url, headers=as_user("alice"))).json()["draft"] is None
    await save(client, cid, "half")
    assert (await client.get(url, headers=as_user("alice"))).json()["draft"] == "half"
    assert (await client.get(url, headers=as_user("bob"))).status_code == 404
