"""M3.5: the request-body cap (security.BodyCapMiddleware). A declared
Content-Length above ``BUNGALOW_MAX_BODY_KB`` is a 413 before a byte is
read; a lying header meets the byte counter and is a 413 too; the boundary
is exact; the multipart upload route keeps its own (larger) cap; and the
413 rides out through the same header middlewares as every other response.
"""

import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
from conftest import UPLOAD_HEADERS, app_with, as_user, seed_model, upload_attachment
from fake_openai import FakeOpenAI
from fastapi import FastAPI

from bungalow.config import load_settings
from bungalow.main import API_CACHE_CONTROL
from bungalow.security import BODY_TOO_LARGE_DETAIL

JSON = {"Content-Type": "application/json"}
# Well over the 256 KB default: the review's scenario, a prompt body that
# would otherwise be buffered whole and then echoed back by the 422.
BIG_PROMPT = json.dumps({"name": "big", "body": "x" * 300_000}).encode()


async def chunked(data: bytes, size: int = 65_536) -> AsyncIterator[bytes]:
    for offset in range(0, len(data), size):
        yield data[offset : offset + size]


async def start_conversation(app: FastAPI, client: httpx.AsyncClient) -> str:
    await seed_model(app)
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def draft_body(chars: int) -> bytes:
    """A draft PUT body of exactly ``DRAFT_OVERHEAD + chars`` bytes."""
    return b'{"draft": "' + b"x" * chars + b'"}'


DRAFT_OVERHEAD = len(draft_body(0))


def test_settings_read_the_cap() -> None:
    assert load_settings(env={}).max_body_kb == 256
    assert load_settings(env={"BUNGALOW_MAX_BODY_KB": "64"}).max_body_kb == 64


async def test_declared_oversize_body_is_413_before_the_route(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/prompts", content=BIG_PROMPT, headers={**as_user("alice"), **JSON}
    )
    assert response.status_code == 413
    assert response.json() == {"detail": BODY_TOO_LARGE_DETAIL}
    # Innermost registration: the 413 still carries the cache rule and the
    # security headers the outer middlewares add.
    assert response.headers["Cache-Control"] == API_CACHE_CONTROL
    assert "Content-Security-Policy" in response.headers
    listing = await client.get("/api/prompts", headers=as_user("alice"))
    assert listing.json()["mine"] == []


async def test_declared_oversize_body_is_refused_before_a_byte_is_read(
    client: httpx.AsyncClient,
) -> None:
    """Pins the header check: no chunk of the body is pulled before the 413
    (the counter alone would pull up to the cap first)."""
    pulled = 0

    async def counted() -> AsyncIterator[bytes]:
        nonlocal pulled
        async for chunk in chunked(BIG_PROMPT):
            pulled += 1
            yield chunk

    response = await client.post(
        "/api/prompts",
        content=counted(),
        headers={**as_user("alice"), **JSON, "Content-Length": str(len(BIG_PROMPT))},
    )
    assert response.status_code == 413
    assert pulled == 0


async def test_lying_content_length_meets_the_counter(client: httpx.AsyncClient) -> None:
    """Pins the counting path: a small declared length passes the header
    check, so without the counter this is the route's 422, not a 413."""
    response = await client.post(
        "/api/prompts",
        content=chunked(BIG_PROMPT),
        headers={**as_user("alice"), **JSON, "Content-Length": "512"},
    )
    assert response.status_code == 413
    assert response.json() == {"detail": BODY_TOO_LARGE_DETAIL}


async def test_cap_boundary_is_exact(tmp_path: Path, fake_openai: FakeOpenAI) -> None:
    async with app_with(tmp_path, fake_openai, max_body_kb=1) as (app, client):
        conversation_id = await start_conversation(app, client)
        url = f"/api/conversations/{conversation_id}/draft"
        headers = {**as_user("alice"), **JSON}
        fill = 1024 - DRAFT_OVERHEAD
        at_cap = draft_body(fill)
        assert len(at_cap) == 1024
        response = await client.put(url, content=at_cap, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["draft"] == "x" * fill

        one_over = draft_body(fill + 1)
        response = await client.put(url, content=one_over, headers=headers)
        assert response.status_code == 413  # declared
        response = await client.put(
            url, content=chunked(one_over, size=512), headers={**headers, "Content-Length": "10"}
        )
        assert response.status_code == 413  # counted
        detail = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
        assert detail.json()["draft"] == "x" * fill  # neither oversize body landed


async def test_multipart_upload_route_keeps_its_own_cap(
    tmp_path: Path, fake_openai: FakeOpenAI
) -> None:
    """An upload above BUNGALOW_MAX_BODY_KB but under BUNGALOW_MAX_UPLOAD_MB
    still lands: the middleware skips the one route that counts for itself."""
    async with app_with(tmp_path, fake_openai, max_body_kb=1) as (app, client):
        await seed_model(app)
        uploaded = await upload_attachment(client, b"a" * 3000, filename="notes.txt")
        assert uploaded["size"] == 3000
        # Control on the same app: a JSON body of that size is over the cap.
        response = await client.post(
            "/api/prompts",
            content=json.dumps({"name": "n", "body": "a" * 3000}).encode(),
            headers={**as_user("alice"), **JSON},
        )
        assert response.status_code == 413


async def test_only_a_real_upload_skips_the_cap(tmp_path: Path, fake_openai: FakeOpenAI) -> None:
    """M9.2a: the cap is skipped for an upload route only with that route's
    own Content-Type AND the upload header. JSON at the attachment route is
    capped like any other body, and the stream route's real uploads are not
    (they count against their declared length, the per-file cap and the
    quota)."""
    async with app_with(tmp_path, fake_openai, max_body_kb=1) as (_, client):
        big_json = json.dumps({"file": "a" * 3000}).encode()
        capped = await client.post(
            "/api/attachments", content=big_json, headers={**as_user("alice"), **JSON}
        )
        assert capped.status_code == 413  # the route itself would answer 400
        assert capped.json() == {"detail": BODY_TOO_LARGE_DETAIL}
        project = await client.post("/api/projects", json={"name": "P"}, headers=as_user("alice"))
        url = f"/api/projects/{project.json()['id']}/files"
        uploaded = await client.post(
            url,
            content=b"a" * 3000,
            headers={
                **as_user("alice"),
                **UPLOAD_HEADERS,
                "Content-Type": "application/octet-stream",
                "X-Bungalow-Filename": "big.txt",
            },
        )
        assert uploaded.status_code == 201, uploaded.text
        assert uploaded.json()["entry"]["size"] == 3000
