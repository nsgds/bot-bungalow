"""The API's description is one document, ``/openapi.json``. FastAPI's pages
of it are off: they load their scripts from a CDN, which the app's own CSP
refuses. With the SPA built, their paths fall to the app shell like any
unknown path."""

import httpx
from conftest import as_user
from fastapi import FastAPI

PAGES = ("/docs", "/redoc", "/docs/oauth2-redirect")


def test_only_openapi_describes_the_api(app: FastAPI) -> None:
    paths = {getattr(route, "path", None) for route in app.routes}
    assert "/openapi.json" in paths
    assert not set(PAGES) & paths


async def test_its_pages_are_not_served(client: httpx.AsyncClient) -> None:
    headers = as_user("alice")
    assert (await client.get("/openapi.json", headers=headers)).status_code == 200
    shell = await client.get("/", headers=headers)
    for path in PAGES:
        response = await client.get(path, headers=headers)
        assert b"swagger" not in response.content.lower() and b"redoc" not in response.content
        if shell.status_code == 200:
            assert response.content == shell.content  # the app shell
        else:
            assert response.status_code == 404
