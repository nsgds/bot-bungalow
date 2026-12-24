"""A previewed web page's links are inert: ``<a`` and ``<area`` starts are
renamed like the hint and frame tags, so a click in the sandboxed frame
navigates nowhere (no connection to a host the page names); the link's text
still shows. Tags that only begin with the same letters are left alone."""

import re

import httpx
import pytest
from fastapi import FastAPI
from test_file_preview import IFRAME, get, page

from bungalow.routes import files as files_routes

LIVE_LINK = re.compile(rb"(?i)<(a|area)(?=[\s/>])")


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (b"<a href=x>go</a>", b'<wbr data-x="a" href=x>go</a>'),
        (b"<AREA href=x>", b'<wbr data-x="AREA" href=x>'),
        (b"<a\nhref=x>", b'<wbr data-x="a"\nhref=x>'),
        (b"<a/>", b'<wbr data-x="a"/>'),
        (
            b'<svg><a xlink:href="https://x.example/"><text>t</text></a></svg>',
            b'<svg><wbr data-x="a" xlink:href="https://x.example/"><text>t</text></a></svg>',
        ),
        (
            b'<map name=m><area shape=rect href="https://x.example/"></map>',
            b'<map name=m><wbr data-x="area" shape=rect href="https://x.example/"></map>',
        ),
    ],
)
def test_link_starts_are_renamed(given: bytes, expected: bytes) -> None:
    out = files_routes.neutralise_hint_tags(given)
    assert out == expected
    assert LIVE_LINK.search(out) is None


def test_tags_that_only_start_alike_are_left_alone() -> None:
    page = b"<abbr>x</abbr><address>y</address><article><aside><audio></audio><a-x><areas>"
    assert files_routes.neutralise_hint_tags(page) == page


async def test_a_served_page_has_no_live_link(app: FastAPI, client: httpx.AsyncClient) -> None:
    written = (
        b"<p>See <a href=https://canary.example/>the canary</a>.</p>"
        b'<img usemap=#m src="data:image/gif;base64,R0lGODlhAQABAAAAACw=">'
        b"<map name=m><AREA href=https://canary.example/area></map>"
    )
    _, _, url = await page(client, written, "links.html")
    response = await get(client, url, IFRAME)
    assert response.status_code == 200, response.text
    assert LIVE_LINK.search(response.content) is None
    assert b"the canary" in response.content
