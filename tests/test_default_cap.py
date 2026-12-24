"""M16 A3: a model row whose output cap was left blank is marked default
and keeps following its context length; a typed cap stays as typed. The
flag is set at write time by the one writer (the upsert), and every reader
keeps reading the stored number."""

from typing import Any

import httpx
from conftest import as_admin
from test_admin import create_endpoint, put_model

from bungalow.routes.admin import default_output_cap


async def row_of(client: httpx.AsyncClient, endpoint_id: str, model: str) -> dict[str, Any]:
    detail = await client.get(f"/api/admin/endpoints/{endpoint_id}", headers=as_admin())
    entry = next(m for m in detail.json()["models"] if m["model"] == model)
    return entry["settings"]


async def test_a_blank_cap_is_default_and_follows_the_context(client: httpx.AsyncClient) -> None:
    endpoint = await create_endpoint(client)
    saved = await put_model(client, endpoint["id"], "m", context_length=32768)
    assert (saved.json()["max_output_tokens"], saved.json()["max_output_is_default"]) == (
        8192,
        True,
    )
    moved = await put_model(client, endpoint["id"], "m", context_length=8192)
    assert (moved.json()["max_output_tokens"], moved.json()["max_output_is_default"]) == (
        default_output_cap(8192),
        True,
    )
    explicit_null = await put_model(
        client, endpoint["id"], "m", context_length=65536, max_output_tokens=None
    )
    assert explicit_null.json()["max_output_tokens"] == 16384
    assert explicit_null.json()["max_output_is_default"] is True
    assert (await row_of(client, endpoint["id"], "m"))["max_output_is_default"] is True


async def test_a_typed_cap_stays_as_typed_when_the_context_moves(
    client: httpx.AsyncClient,
) -> None:
    endpoint = await create_endpoint(client)
    saved = await put_model(
        client, endpoint["id"], "m", context_length=32768, max_output_tokens=8192
    )
    assert saved.json()["max_output_is_default"] is False
    moved = await put_model(
        client, endpoint["id"], "m", context_length=65536, max_output_tokens=8192
    )
    assert (moved.json()["max_output_tokens"], moved.json()["max_output_is_default"]) == (
        8192,
        False,
    )
    assert (await row_of(client, endpoint["id"], "m"))["max_output_is_default"] is False


async def test_blanking_a_typed_cap_makes_it_default_and_typing_one_undoes_it(
    client: httpx.AsyncClient,
) -> None:
    endpoint = await create_endpoint(client)
    await put_model(client, endpoint["id"], "m", context_length=32768, max_output_tokens=4096)
    blanked = await put_model(client, endpoint["id"], "m", context_length=32768)
    assert (blanked.json()["max_output_tokens"], blanked.json()["max_output_is_default"]) == (
        8192,
        True,
    )
    typed = await put_model(
        client, endpoint["id"], "m", context_length=32768, max_output_tokens=8192
    )
    assert typed.json()["max_output_is_default"] is False
