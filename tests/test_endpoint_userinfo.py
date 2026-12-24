"""A password in an endpoint's URL (``http://user:password@host``) is
never returned or logged in clear: the admin routes mask it (the username
stays), a rename that sends the masked URL back keeps the stored password,
and httpx's request lines are masked by a filter on its logger."""

import logging

import httpx
import pytest
from conftest import as_admin, as_user, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_files_upload import query

from bungalow.log import mask_userinfo

SECRET_URL = "http://bob:s3cret@fake"
MASKED_URL = "http://bob:****@fake"


def test_mask_userinfo_hides_only_the_password() -> None:
    assert mask_userinfo(SECRET_URL + "/v1/models") == MASKED_URL + "/v1/models"
    for plain in ("http://fake", "http://bob@fake:8000", "http://fake:8000/a@b"):
        assert mask_userinfo(plain) == plain


def test_mask_userinfo_masks_a_password_holding_a_raw_at() -> None:
    assert mask_userinfo("http://u:pa@ss@h/v1") == "http://u:****@h/v1"
    assert mask_userinfo("GET http://u:p@a@s@h:8000/v1 200") == "GET http://u:****@h:8000/v1 200"
    # Controls: an @ past the authority is no password.
    for plain in ("http://h:8000/a@b", "http://h:8000?x=a@b", "http://h#a:b@c"):
        assert mask_userinfo(plain) == plain


async def test_the_routes_never_return_the_password(client: httpx.AsyncClient) -> None:
    created = await client.post(
        "/api/admin/endpoints",
        json={"name": "router", "base_url": SECRET_URL},
        headers=as_admin(),
    )
    assert created.status_code == 201, created.text
    assert created.json()["base_url"] == MASKED_URL
    endpoint_id = created.json()["id"]
    listed = await client.get("/api/admin/endpoints", headers=as_admin())
    one = await client.get(f"/api/admin/endpoints/{endpoint_id}", headers=as_admin())
    for response in (created, listed, one):
        assert "s3cret" not in response.text


async def test_a_rename_sending_the_masked_url_back_keeps_the_password(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    created = await client.post(
        "/api/admin/endpoints",
        json={"name": "router", "base_url": SECRET_URL},
        headers=as_admin(),
    )
    endpoint_id = created.json()["id"]
    shown = (await client.get(f"/api/admin/endpoints/{endpoint_id}", headers=as_admin())).json()
    renamed = await client.put(
        f"/api/admin/endpoints/{endpoint_id}",
        json={"name": "renamed", "base_url": shown["base_url"]},
        headers=as_admin(),
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "renamed" and "s3cret" not in renamed.text
    stored = "SELECT base_url FROM endpoints WHERE id = ?"
    assert await query(app, stored, endpoint_id) == [(SECRET_URL,)]
    # The mask on another URL can't stand for the password: it is asked for.
    moved = await client.put(
        f"/api/admin/endpoints/{endpoint_id}",
        json={"name": "renamed", "base_url": "http://bob:****@elsewhere"},
        headers=as_admin(),
    )
    assert moved.status_code == 422
    assert moved.json()["detail"] == "Enter the endpoint's password again."
    assert await query(app, stored, endpoint_id) == [(SECRET_URL,)]
    # A new password replaces it.
    changed = await client.put(
        f"/api/admin/endpoints/{endpoint_id}",
        json={"name": "renamed", "base_url": "http://bob:n3w@fake"},
        headers=as_admin(),
    )
    assert changed.status_code == 200
    assert await query(app, stored, endpoint_id) == [("http://bob:n3w@fake",)]


async def test_a_send_logs_no_password(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    await seed_model(app, base_url=SECRET_URL)
    chat = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model"},
        headers=as_user("alice"),
    )
    response = await client.post(
        f"/api/conversations/{chat.json()['id']}/messages",
        json={"content": "hello"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201, response.text
    requests = [r for r in caplog.records if r.name == "httpx"]
    assert requests and any(MASKED_URL in r.getMessage() for r in requests)
    assert "s3cret" not in caplog.text
