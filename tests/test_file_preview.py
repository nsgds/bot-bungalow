"""The static preview of a project page or drawing
(``GET …/versions/{v}/preview``) and the security headers' one named
exception: the type from the name alone, framed only (a fixed HTML page
otherwise, which a frame shows), ``<meta``/``<link``/``<base`` and the frame
tags renamed to an inert ``<wbr`` with the rest byte-identical (the four
parser bypasses, a srcdoc's entity-encoded hints, frame navigations and a
boilerplate page pinned), UTF-16 served as UTF-8, the size ceiling; the
literal preview header set on every response at that path, errors included,
and the app's set everywhere else — near misses included; the app's CSP
unchanged. Expectations are literal, never the constants themselves."""

import codecs
import re

import httpx
import pytest
from conftest import as_user
from fastapi import FastAPI
from test_files_upload import new_project, query
from test_project_attach import upload
from test_security_headers import EXPECTED_HEADERS, assert_security_headers

from bungalow.routes import files as files_routes

PREVIEW_HEADERS = {
    "Content-Security-Policy": (
        "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:;"
        " font-src data:; form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "SAMEORIGIN",
    "X-DNS-Prefetch-Control": "off",
}
IFRAME = {"Sec-Fetch-Dest": "iframe"}
IMAGE = {"Sec-Fetch-Dest": "image"}
FRAMED_ONLY = b"<p>Preview needs an https:// address and a current browser. Use Source.</p>"
BOILERPLATE = (
    b"<!doctype html>\n<html lang=\"en\">\n<head>\n"
    b"<meta charset=\"utf-8\">\n"
    b"<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
    b"<META HTTP-EQUIV=refresh CONTENT=\"0;url=https://example.com/?leak\">\n"
    b"<link rel=\"stylesheet\" href=\"https://cdn.example.com/site.css\">\n"
    b"<link\trel=preconnect href=https://tracker.example.com>\n"
    b"<base href=\"https://example.com/\"/>\n"
    b"<title>Seed list</title>\n<style>body { color: teal }</style>\n"
    b"</head>\n<body><main><h1>Seeds</h1><p>metadata and basefont stay</p></main>\n"
    b"<metadata>x</metadata><basefont size=3><linkx></body>\n</html>\n"
)
LIVE_HINT = re.compile(rb"(?i)<(meta|link|base)[\t\n\f\r /> ]")


def assert_preview_headers(response: httpx.Response) -> None:
    for name, value in PREVIEW_HEADERS.items():
        assert response.headers.get(name) == value, f"missing/wrong {name}"


async def page(
    client: httpx.AsyncClient, data: bytes, name: str, uid: str = "alice"
) -> tuple[str, str, str]:
    """Upload a file; ``(project id, file id, preview URL)``."""
    project_id = await new_project(client, uid=uid)
    entry = await upload(client, project_id, data, name, uid=uid)
    url = (
        f"/api/projects/{project_id}/files/{entry['id']}/versions/{entry['latest']['id']}/preview"
    )
    return project_id, entry["id"], url


async def get(
    client: httpx.AsyncClient, url: str, headers: dict[str, str] | None = None, uid: str = "alice"
) -> httpx.Response:
    return await client.get(url, headers=as_user(uid) | (headers or {}))


async def test_a_page_previews_as_html_with_the_hint_tags_renamed(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, _, url = await page(client, BOILERPLATE, "Seeds.HTML")
    before = await query(app, "SELECT updated_at FROM projects")
    response = await get(client, url, IFRAME)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-disposition"].startswith('inline; filename="Seeds.HTML"')
    assert_preview_headers(response)
    body = response.content
    # No hint tag survives, nothing turns into visible text, and the rest is as written.
    assert LIVE_HINT.search(body) is None
    assert b"&lt;" not in body
    assert body.count(b'<wbr data-x="meta"') == 2
    assert body.count(b'<wbr data-x="META"') == 1
    assert body.count(b'<wbr data-x="link"') == 2
    assert b'<wbr data-x="base" href="https://example.com/"/>' in body
    assert b"<metadata>x</metadata><basefont size=3><linkx>" in body
    assert re.sub(rb'<wbr data-x="(\w+)"', rb"<\1", body) == BOILERPLATE
    # Previewing is not activity.
    assert await query(app, "SELECT updated_at FROM projects") == before
    assert project_id


@pytest.mark.parametrize(
    "bypass",
    [
        b'<!--><meta http-equiv=refresh content="0;url=https://x.example/">-->',
        b'<!---><meta http-equiv=refresh content="0;url=https://x.example/">-->',
        b'<!-- --!><meta http-equiv=refresh content="0;url=https://x.example/"> -->',
        b'<svg><style><meta http-equiv=refresh content="0;url=https://x.example/"></style></svg>',
    ],
)
def test_the_parser_bypasses_are_neutralised_textually(bypass: bytes) -> None:
    out = files_routes.neutralise_hint_tags(bypass)
    assert LIVE_HINT.search(out) is None
    assert out == bypass.replace(b"<meta", b'<wbr data-x="meta"')


def test_the_neutralisation_touches_only_tag_starts() -> None:
    cases = {
        b"<meta>": b'<wbr data-x="meta">',
        b"<LiNk/>": b'<wbr data-x="LiNk"/>',
        b"<base\nhref=x>": b'<wbr data-x="base"\nhref=x>',
        b"<meta\x0crel>": b'<wbr data-x="meta"\x0crel>',
        b"<metadata><basefont><links><meta-x>": b"<metadata><basefont><links><meta-x>",
        b"<frameset><iframes><objects></iframe>": b"<frameset><iframes><objects></iframe>",
        b"&lt;meta x> </meta> text meta link": b"&lt;meta x> </meta> text meta link",
        b"<meta": b"<meta",
    }
    for given, expected in cases.items():
        assert files_routes.neutralise_hint_tags(given) == expected, given


LIVE_FRAME = re.compile(rb"(?i)<(iframe|frame|object|embed|portal|fencedframe)(?=[\s/>])")


@pytest.mark.parametrize(
    "page",
    [
        # A srcdoc document is entity-decoded by the browser, where no
        # pattern over the bytes can see its hint tags.
        b'<iframe srcdoc="&lt;link rel=preconnect href=https://h.attacker.example&gt;"></iframe>',
        b'<IFRAME srcdoc="&#60;LINK rel=preconnect href=https://h.attacker.example&#62;">',
        # A frame's navigation connects before the policy refuses it.
        b'<iframe src="https://beacon.attacker.example/"></iframe>',
        b"<frameset><frame src=https://beacon.attacker.example/fr></frameset>",
        b"<object data=https://x.example/o></object><embed src=https://x.example/e>",
        b"<portal src=https://x.example/p><fencedframe src=https://x.example/f>",
    ],
)
def test_frames_that_open_a_document_or_a_navigation_are_neutralised(page: bytes) -> None:
    out = files_routes.neutralise_hint_tags(page)
    assert LIVE_FRAME.search(out) is None and LIVE_HINT.search(out) is None
    assert re.sub(rb'<wbr data-x="(\w+)"', rb"<\1", out) == page
    assert b"<wbr data-x=" in out


async def test_a_drawing_previews_as_an_image_left_as_written(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    drawing = b'<svg xmlns="http://www.w3.org/2000/svg"><metadata/><rect width="4"/></svg>'
    _, _, url = await page(client, drawing, "logo.svg")
    response = await get(client, url, IMAGE)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "image/svg+xml; charset=utf-8"
    assert response.content == drawing
    assert_preview_headers(response)


async def test_utf16_is_served_as_utf8(app: FastAPI, client: httpx.AsyncClient) -> None:
    text = "<p>café <link rel=icon href=x></p>"
    _, _, url = await page(client, codecs.BOM_UTF16_BE + text.encode("utf-16-be"), "p.htm")
    response = await get(client, url, IFRAME)
    assert response.status_code == 200, response.text
    assert response.content == '<p>café <wbr data-x="link" rel=icon href=x></p>'.encode()


@pytest.mark.parametrize(
    ("dest", "name"),
    [
        (None, "a.html"),
        ({"Sec-Fetch-Dest": "document"}, "a.html"),
        (IMAGE, "a.html"),
        (IFRAME, "a.svg"),
        ({"Sec-Fetch-Dest": "empty"}, "a.svg"),
    ],
)
async def test_only_the_frame_or_the_image_is_served(
    app: FastAPI, client: httpx.AsyncClient, dest: dict[str, str] | None, name: str
) -> None:
    _, _, url = await page(client, b"<svg xmlns='http://www.w3.org/2000/svg'/>", name)
    response = await get(client, url, dest)
    assert response.status_code == 422
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.content == FRAMED_ONLY
    assert response.headers["cache-control"] == "private, no-store"
    assert_preview_headers(response)


async def test_the_name_decides_never_the_bytes(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    from conftest import png_bytes

    for data, name in (
        (b"<html><body>looks like a page</body></html>", "page.txt"),
        (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "drawing"),
        (b"<p>x</p>", "p.html.md"),
        (b"<p>x</p>", "p.ıtml"),
        (png_bytes(), "picture.svg"),
    ):
        _, _, url = await page(client, data, name)
        response = await get(client, url, IFRAME)
        assert response.status_code == 422, name
        assert response.json()["detail"] == {
            "error": "no_preview",
            "message": "Only web pages and SVG drawings have a preview.",
            "reason": "type",
        }
        assert_preview_headers(response)


async def test_a_page_past_the_ceiling_is_refused(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, url = await page(client, b"<p>" + b"x" * 64 + b"</p>", "big.html")
    monkeypatch.setattr(files_routes, "PREVIEW_MAX_BYTES", 64)
    response = await get(client, url, IFRAME)
    assert response.status_code == 422
    assert response.json()["detail"]["reason"] == "too_large"
    assert_preview_headers(response)


async def test_another_users_file_is_the_same_404_with_the_preview_set(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    _, _, url = await page(client, b"<p>mine</p>", "a.html")
    response = await get(client, url, IFRAME, uid="bob")
    assert response.status_code == 404
    assert response.json() == {"detail": "project not found"}
    assert_preview_headers(response)


async def test_near_misses_of_the_preview_path_get_the_apps_set(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    _, _, url = await page(client, b"<p>mine</p>", "a.html")
    base = url.removesuffix("/preview")
    for near in (f"{url}/x", f"{url}x", f"{base}/previe", f"/x{url}", f"{base}/text/preview"):
        response = await get(client, near, IFRAME)
        # The SPA's fallback answers a path outside /api/ when web/dist is built.
        assert response.status_code in (200, 404, 405, 422), (near, response.status_code)
        assert response.status_code != 200 or not near.startswith("/api/"), near
        assert_security_headers(response)
        assert "X-DNS-Prefetch-Control" not in response.headers
    posted = await client.post(
        url, headers=as_user("alice") | IFRAME | {"Content-Type": "application/json"}
    )
    assert posted.status_code == 405
    assert_security_headers(posted)
    # The text preview beside it keeps the app's set.
    text = await get(client, f"{base}/text")
    assert text.status_code == 200
    assert_security_headers(text)


def test_the_apps_csp_keeps_its_frame_rules() -> None:
    """The frame's own navigations are bounded by the app's policy, which
    falls back to ``default-src 'self'``: it must never gain a frame-src or
    child-src, nor lose that default."""
    from bungalow import main

    policy = main.SECURITY_HEADERS["Content-Security-Policy"]
    assert policy == EXPECTED_HEADERS["Content-Security-Policy"]
    directives = [part.strip().split(" ", 1)[0] for part in policy.split(";")]
    assert "default-src" in directives
    assert "default-src 'self'" in policy
    assert not {"frame-src", "child-src"} & set(directives)
    assert main.PREVIEW_ROUTE.fullmatch("/api/projects/p/files/f/versions/v/preview")
    for miss in (
        "/api/projects/p/files/f/versions/v/preview/x",
        "/api/projects/p/files/f/versions/v/previewx",
        "/api/projects/p/files/f/versions/v/w/preview",
        "/api/projects//files/f/versions/v/preview",
    ):
        assert not main.PREVIEW_ROUTE.fullmatch(miss), miss
