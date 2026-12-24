"""Static security headers on API and SPA
responses alike, HTTPException error paths included. The CSP is the app-level backstop
behind the frontend's tightened DOMPurify profile (the audit's injected form,
full-viewport style overlay, and remote-image exfiltration all need what it
forbids). Expectations are literal here — asserting against
``main.SECURITY_HEADERS`` would pin the constant to itself."""

from pathlib import Path
from typing import Any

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


async def test_the_stream_upload_route_takes_octet_stream_with_the_header_only(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """M9.2a: the project file upload is the one route taking a raw
    ``application/octet-stream`` body, and only with the upload header;
    octet-stream is 415 everywhere else, and the stream route refuses JSON
    and multipart. Every short-circuit carries the security headers."""
    response = await client.post("/api/projects", json={"name": "P"}, headers=as_user("alice"))
    url = f"/api/projects/{response.json()['id']}/files"
    identity = as_user("alice")
    octet = {"Content-Type": "application/octet-stream"}
    named = {"X-Bungalow-Filename": "a.txt"}

    ok = await client.post(url, content=b"hi", headers=identity | octet | named | UPLOAD_HEADERS)
    assert ok.status_code == 201, ok.text
    assert_security_headers(ok)

    ungated = await client.post(url, content=b"hi", headers=identity | octet | named)
    assert ungated.status_code == 403
    assert ungated.json() == {"detail": "missing upload header"}
    assert_security_headers(ungated)

    for refused in (
        await client.post(url, json={"x": 1}, headers=identity | UPLOAD_HEADERS),
        await client.post(
            url, files={"file": ("a.txt", b"hi", "text/plain")}, headers=identity | UPLOAD_HEADERS
        ),
        await client.post(url, content=b"hi", headers=identity | named),  # no type at all
    ):
        assert refused.status_code == 415
        assert refused.json() == {"detail": "Content-Type must be application/octet-stream"}
        assert_security_headers(refused)

    for elsewhere in ("/api/attachments", "/api/prompts", f"{url}/extra", "/api/projects"):
        response = await client.post(
            elsewhere, content=b"hi", headers=identity | octet | UPLOAD_HEADERS
        )
        assert response.status_code == 415, elsewhere
        assert response.json() == {"detail": "Content-Type must be application/json"}
    # The stream route is POST only: a PUT there is an ordinary JSON-only request.
    put = await client.put(url, content=b"hi", headers=identity | octet | UPLOAD_HEADERS)
    assert put.status_code == 415
    # Cross-site is refused before any of this.
    cross = await client.post(
        url,
        content=b"hi",
        headers=identity | octet | named | UPLOAD_HEADERS | {"Sec-Fetch-Site": "cross-site"},
    )
    assert cross.status_code == 403
    assert cross.json() == {"detail": "cross-site request rejected"}


async def test_the_sealed_attachment_upload_is_gated_like_the_file_upload(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """E2: an encrypted project's raw attachment upload needs the upload
    header and octet-stream, and cross-site is refused before either."""
    response = await client.post("/api/projects", json={"name": "P"}, headers=as_user("alice"))
    url = f"/api/projects/{response.json()['id']}/attachments"
    identity = as_user("alice")
    octet = {"Content-Type": "application/octet-stream"}
    named = {"X-Bungalow-Filename": "a.txt"}
    ungated = await client.post(url, content=b"hi", headers=identity | octet | named)
    assert ungated.status_code == 403
    assert ungated.json() == {"detail": "missing upload header"}
    as_json = await client.post(url, json={"x": 1}, headers=identity | UPLOAD_HEADERS)
    assert as_json.status_code == 415
    cross = await client.post(
        url,
        content=b"hi",
        headers=identity | octet | named | UPLOAD_HEADERS | {"Sec-Fetch-Site": "cross-site"},
    )
    assert cross.status_code == 403
    assert cross.json() == {"detail": "cross-site request rejected"}
    plain = await client.post(url, content=b"hi", headers=identity | octet | named | UPLOAD_HEADERS)
    assert plain.status_code == 409
    assert_security_headers(plain)


def test_upload_route_and_kind_matchers() -> None:
    from bungalow.security import upload_kind, upload_route

    assert upload_route("POST", "/api/attachments") == "multipart"
    assert upload_route("POST", "/api/projects/p1/files") == "stream"
    assert upload_route("POST", "/api/projects/p1/attachments") == "stream"
    for method, path in (
        ("POST", "/api/projects/p1/attachments/x"),
        ("PUT", "/api/projects/p1/files"),
        ("POST", "/api/projects/p1/files/x"),
        ("POST", "/api/projects//files"),
        ("POST", "/api/projects/a/b/files"),
        ("POST", "/api/attachments/x"),
    ):
        assert upload_route(method, path) is None, (method, path)
    gate = {"x-bungalow-upload": "1"}
    stream = {"content-type": "application/octet-stream"}
    multipart = {"content-type": "multipart/form-data; boundary=x"}
    assert upload_kind("POST", "/api/projects/p/files", stream | gate) == "stream"
    assert upload_kind("POST", "/api/attachments", multipart | gate) == "multipart"
    assert upload_kind("POST", "/api/projects/p/files", stream) is None
    assert upload_kind("POST", "/api/projects/p/files", multipart | gate) is None
    assert upload_kind("POST", "/api/attachments", stream | gate) is None
    json_type = {"content-type": "application/json"}
    assert upload_kind("POST", "/api/attachments", json_type | gate) is None


# --- lone surrogates -----------------------------------------------------------


async def test_a_lone_surrogate_anywhere_in_a_json_body_is_a_422_not_a_500(
    app: FastAPI,
) -> None:
    """M9.2a: one guard ahead of every route. A lone surrogate can't be
    bound by SQLite, and a validation error echoing one can't be encoded:
    each value below was a bare 500 without the security headers. A key
    counts too, and so do the raw bytes of an encoded surrogate (JSON
    decodes them)."""
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        alice = as_user("alice") | {"Content-Type": "application/json"}
        created = await client.post("/api/projects", json={"name": "P"}, headers=alice)
        project = f"/api/projects/{created.json()['id']}"
        cases = [
            ("POST", f"{project}/folders", rb'{"name": "x", "on_conflict": "\ud800"}'),
            ("POST", f"{project}/folders", rb'{"parent_id": "\ud800"}'),
            ("POST", f"{project}/files/check", rb'{"files": [{"dir": "\ud800"}]}'),
            ("POST", "/api/projects", b'{"name": "\\ud800' + b"a" * 300 + b'"}'),
            ("POST", "/api/prompts", rb'{"name": "n", "body": "b\udfff"}'),
            ("PUT", project, rb'{"name": "ok", "\ud800": 1}'),  # a key
            ("POST", "/api/prompts", b'{"name": "n", "body": "raw \xed\xa0\x80"}'),
        ]
        for method, path, body in cases:
            response = await client.request(method, path, content=body, headers=alice)
            assert response.status_code == 422, (path, body, response.text)
            assert response.json()["detail"] == {
                "error": "bad_character",
                "message": "The request contains a character that can't be stored.",
            }
            assert_security_headers(response)
        # The controls: the same shapes without the surrogate get the route's own answer.
        wrong = await client.post(
            f"{project}/folders", json={"name": "x", "on_conflict": "zzz"}, headers=alice
        )
        assert wrong.status_code == 422 and isinstance(wrong.json()["detail"], list)
        paired = await client.post(
            "/api/prompts", content=rb'{"name": "n", "body": "\ud83d\ude00"}', headers=alice
        )
        assert paired.status_code == 201, paired.text  # a pair is one character
        # Upload bodies are never read by the guard.
        streamed = await client.post(
            f"{project}/files",
            content=b"\xed\xa0\x80",
            headers=as_user("alice")
            | UPLOAD_HEADERS
            | {"Content-Type": "application/octet-stream", "X-Bungalow-Filename": "s.bin"},
        )
        assert streamed.status_code == 201, streamed.text


async def test_a_lone_surrogate_in_a_path_value_is_a_422(app: FastAPI) -> None:
    """Servers decode the path with replacement characters, so only a raw
    ASGI scope can carry one; the guard covers path and query values all
    the same. A JSON-typed request whose client is gone before the guard
    reads its body is no error of the guard's."""

    async def get(path: str, json_type: bool = False, gone: bool = False) -> int:
        headers = [(k.lower().encode(), v.encode()) for k, v in as_user("alice").items()]
        if json_type:
            headers.append((b"content-type", b"application/json"))
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8", "surrogatepass"),
            "query_string": b"",
            "root_path": "",
            "headers": headers,
            "client": ("127.0.0.1", 1),
            "server": ("t", 80),
        }
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            if gone:
                return {"type": "http.disconnect"}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app(scope, receive, send)
        return int(sent[0]["status"])

    assert await get("/api/projects/\ud800/folders/root") == 422
    assert await get("/api/projects/\ufffd/folders/root") == 404  # the control
    assert await get("/api/projects/\ufffd/folders/root", json_type=True, gone=True) == 404
