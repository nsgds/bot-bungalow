"""Per-user settings: the defaults without a row (and GET creating
none), the PUT round trip and upsert, strict validation — every key
required (the M8.5 ``font`` and ``text_size`` ids included), strict
booleans, the id pattern on all three ids, and no unknown key, the
retired ``default_reasoning`` included — and per-user scoping."""

from typing import Any

import httpx
from conftest import as_user
from fastapi import FastAPI

from bungalow.db import connect, db_path
from bungalow.routes.settings import DEFAULT_SETTINGS

CHOSEN = {
    "color_scheme": "slate",
    "font": "lexend",
    "text_size": "l",
    "default_streaming": False,
}


async def get_settings(client: httpx.AsyncClient, uid: str = "alice") -> dict[str, Any]:
    response = await client.get("/api/settings", headers=as_user(uid))
    assert response.status_code == 200
    return response.json()


async def put_settings(
    client: httpx.AsyncClient, body: dict[str, Any], uid: str = "alice"
) -> httpx.Response:
    return await client.put("/api/settings", json=body, headers=as_user(uid))


async def row_count(app: FastAPI) -> int:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute("SELECT COUNT(*) AS n FROM user_settings")
        return int((await cursor.fetchone())["n"])
    finally:
        await db.close()


async def test_defaults_without_a_row_and_get_creates_none(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    assert await get_settings(client) == DEFAULT_SETTINGS
    # No reasoning default — a new conversation starts at its model's
    # own default level.
    assert await get_settings(client) == {
        "color_scheme": "lavender-light",
        "font": "system",
        "text_size": "m",
        "default_streaming": True,
    }
    assert await row_count(app) == 0


async def test_put_round_trip_and_upsert(app: FastAPI, client: httpx.AsyncClient) -> None:
    response = await put_settings(client, CHOSEN)
    assert response.status_code == 200, response.text
    assert response.json() == CHOSEN
    assert await get_settings(client) == CHOSEN
    assert await row_count(app) == 1

    again = {**CHOSEN, "color_scheme": "paper", "default_streaming": True}
    response = await put_settings(client, again)
    assert response.status_code == 200
    assert response.json() == again
    assert await get_settings(client) == again
    assert await row_count(app) == 1  # upsert, not a second row


async def test_put_validation_is_422_and_changes_nothing(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    rejected: list[dict[str, Any]] = [
        {k: v for k, v in CHOSEN.items() if k != "default_streaming"},  # missing key
        {**CHOSEN, "default_streaming": "true"},  # strict bools
        {**CHOSEN, "default_streaming": 1},
        {**CHOSEN, "default_long_response": False},  # retired in M5.2 with the toggle
        {**CHOSEN, "default_reasoning": True},  # retired in M3.5: an unknown key, like any
        {**CHOSEN, "default_reasoning": False},
        {**CHOSEN, "theme": "dark"},
        {**CHOSEN, "color_scheme": ""},
        {**CHOSEN, "color_scheme": "Slate"},  # upper case
        {**CHOSEN, "color_scheme": "1slate"},  # must start with a letter
        {**CHOSEN, "color_scheme": "lavender_light"},  # underscore
        {**CHOSEN, "color_scheme": "lavender light"},
        {**CHOSEN, "color_scheme": "slate\n"},  # a $-anchored match would pass this
        {**CHOSEN, "color_scheme": "a" * 33},  # 32 is the cap
        {**CHOSEN, "color_scheme": None},
        {k: v for k, v in CHOSEN.items() if k != "font"},  # M8.5: the two ids are required
        {k: v for k, v in CHOSEN.items() if k != "text_size"},
        {**CHOSEN, "font": "Inter"},  # the same shape rule as the scheme
        {**CHOSEN, "font": ""},
        {**CHOSEN, "text_size": "XL"},
        {**CHOSEN, "text_size": "1"},
        {**CHOSEN, "text_size": None},
    ]
    for body in rejected:
        response = await put_settings(client, body)
        assert response.status_code == 422, body
    assert await get_settings(client) == DEFAULT_SETTINGS
    assert await row_count(app) == 0

    # Edges of the pattern: one letter, the 32-char cap, digits and hyphens.
    for scheme in ("a", "a" * 32, "lavender-dark", "s0-1"):
        response = await put_settings(client, {**CHOSEN, "color_scheme": scheme})
        assert response.status_code == 200, scheme
        assert (await get_settings(client))["color_scheme"] == scheme
    # The font and size ids are opaque to the server too: an id the client
    # does not ship is stored and falls back client-side.
    response = await put_settings(client, {**CHOSEN, "font": "no-such-face", "text_size": "xxl"})
    assert response.status_code == 200
    assert (await get_settings(client))["font"] == "no-such-face"


async def test_settings_are_per_user(app: FastAPI, client: httpx.AsyncClient) -> None:
    assert (await put_settings(client, CHOSEN, uid="alice")).status_code == 200
    assert await get_settings(client, "bob") == DEFAULT_SETTINGS
    bobs = {**DEFAULT_SETTINGS, "color_scheme": "paper"}
    assert (await put_settings(client, bobs, uid="bob")).status_code == 200
    assert await get_settings(client, "alice") == CHOSEN
    assert await get_settings(client, "bob") == bobs
    assert await row_count(app) == 2


async def test_requires_identity(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/settings")).status_code == 401
    assert (await client.put("/api/settings", json=CHOSEN)).status_code == 401
