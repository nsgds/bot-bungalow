"""Static security headers on API and SPA
responses alike, HTTPException error paths included. The CSP is the app-level backstop
behind the frontend's tightened DOMPurify profile (the audit's injected form,
full-viewport style overlay, and remote-image exfiltration all need what it
forbids). Expectations are literal here — asserting against
``main.SECURITY_HEADERS`` would pin the constant to itself."""

from pathlib import Path

import httpx
import pytest
from conftest import UPLOAD_HEADERS, as_user, seed_model
from fastapi import FastAPI

from bungalow.config import Settings
from bungalow.main import create_app

EXPECTED_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
}


def assert_security_headers(response: httpx.Response) -> None:
    for name, value in EXPECTED_HEADERS.items():
        assert response.headers.get(name) == value, f"missing/wrong {name}"


async def test_api_responses_carry_security_headers(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get("/api/me", headers=as_user("alice"))
    assert response.status_code == 200
    assert_security_headers(response)


async def test_error_and_csrf_short_circuits_carry_security_headers(
    client: httpx.AsyncClient,
) -> None:
    """The middleware sits outside the routers AND the CSRF middleware, so
    fail-closed 401s and CSRF rejections are covered too."""
    response = await client.get("/api/me")  # no identity headers → 401
    assert response.status_code == 401
    assert_security_headers(response)

    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "x", "model": "y"},
        headers={**as_user("alice"), "Sec-Fetch-Site": "cross-site"},
    )
    assert response.status_code == 403  # the CSRF short-circuit
    assert_security_headers(response)


async def test_spa_responses_carry_security_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
) -> None:
    """The SPA responses (index fallback and a real asset) get the same
    headers — D6's attack renders inside the SPA document, so that response
    is the one the CSP must ride. A stand-in dist dir keeps the test
    independent of whether web/dist is built."""
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>bungalow</title>\n")
    (dist / "app.js").write_text("// bundle stand-in\n")
    monkeypatch.setattr("bungalow.main._static_dir", lambda: dist)

    application = create_app(settings)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            for path in ("/", "/app.js", "/some/client/route"):
                response = await client.get(path)
                assert response.status_code == 200, path
                assert_security_headers(response)


async def test_spa_cache_control_split(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
) -> None:
    """Hashed assets are immutable; stable names (index.html incl. the SPA
    fallback, favicon) must revalidate — without no-cache, a deploy keeps
    serving the old bundle under heuristic freshness until a hard refresh
    (bit the logo deploy on 2026-08-30)."""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>bungalow</title>\n")
    (dist / "favicon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>\n")
    (dist / "assets" / "index-HASH1234.js").write_text("// hashed bundle stand-in\n")
    monkeypatch.setattr("bungalow.main._static_dir", lambda: dist)

    application = create_app(settings)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            revalidating = ("/", "/favicon.svg", "/some/client/route")
            for path in revalidating:
                response = await client.get(path)
                assert response.status_code == 200, path
                assert response.headers.get("Cache-Control") == "no-cache", path
            response = await client.get("/assets/index-HASH1234.js")
            assert response.status_code == 200
            assert (
                response.headers.get("Cache-Control")
                == "public, max-age=31536000, immutable"
            )


async def test_attachment_routes_and_csrf_scope_carry_security_headers(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """M2: the multipart upload (a 201 and its 415 rejection), the served
    bytes (a FileResponse — a different response class from the JSON
    routes), and the CSRF short-circuits the multipart exception must NOT
    widen: cross-site multipart → 403, multipart at a JSON-only route → 415."""
    await seed_model(app)
    identity = {**as_user("alice"), **UPLOAD_HEADERS}
    form = {"endpoint_id": "ep-1", "model": "test-model"}
    uploaded = await client.post(
        "/api/attachments",
        files={"file": ("a.txt", b"hello", "text/plain")},
        data=form,
        headers=identity,
    )
    assert uploaded.status_code == 201
    assert_security_headers(uploaded)

    served = await client.get(f"/api/attachments/{uploaded.json()['id']}", headers=identity)
    assert served.status_code == 200
    assert_security_headers(served)

    rejected = await client.post(
        "/api/attachments",
        files={"file": ("a.bin", b"\xff\xfe\x00garbage", "application/octet-stream")},
        data=form,
        headers=identity,
    )
    assert rejected.status_code == 415
    assert_security_headers(rejected)

    cross_site = await client.post(
        "/api/attachments",
        files={"file": ("a.txt", b"hello", "text/plain")},
        data=form,
        headers={**identity, "Sec-Fetch-Site": "cross-site"},
    )
    assert cross_site.status_code == 403
    assert_security_headers(cross_site)

    elsewhere = await client.post(
        "/api/conversations",
        files={"file": ("a.txt", b"hello", "text/plain")},
        data=form,
        headers=identity,
    )
    assert elsewhere.status_code == 415
    assert_security_headers(elsewhere)

    # The second CSRF gate's 403 is a short-circuit too.
    ungated = await client.post(
        "/api/attachments",
        files={"file": ("a.txt", b"hello", "text/plain")},
        data=form,
        headers=as_user("alice"),
    )
    assert ungated.status_code == 403
    assert_security_headers(ungated)


async def test_api_json_responses_are_private_no_store(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """M3 (audit, lower-severity): the shared-browser rationale that put
    ``private, no-store`` on attachment bytes covers every API body — a
    conversation, /api/me, an error. Routes with their own value keep it
    (SSE's plain ``no-store``); the SPA split above is untouched (its test
    is the control: no /api/ path there)."""
    assert (await client.get("/api/me", headers=as_user("alice"))).headers[
        "cache-control"
    ] == "private, no-store"
    missing = await client.get("/api/no-such-route", headers=as_user("alice"))
    assert missing.status_code == 404
    assert missing.headers["cache-control"] == "private, no-store"
    unauthenticated = await client.get("/api/me")
    assert unauthenticated.status_code == 401
    assert unauthenticated.headers["cache-control"] == "private, no-store"
    listed = await client.get("/api/conversations", headers=as_user("alice"))
    assert listed.status_code == 200
    assert listed.headers["cache-control"] == "private, no-store"
