"""The API's description is served at two paths only, ``/docs`` and
``/openapi.json``: ReDoc and Swagger's OAuth2 redirect page are off. With the
SPA built, those two paths fall to the app shell like any unknown path."""

import httpx
from conftest import as_user
from fastapi import FastAPI


def test_only_docs_and_openapi_describe_the_api(app: FastAPI) -> None:
    paths = {getattr(route, "path", None) for route in app.routes}
    assert {"/docs", "/openapi.json"} <= paths
    assert not {"/redoc", "/docs/oauth2-redirect"} & paths
    assert app.redoc_url is None and app.swagger_ui_oauth2_redirect_url is None


async def test_the_two_paths_serve_no_api_page(client: httpx.AsyncClient) -> None:
    headers = as_user("alice")
    assert (await client.get("/docs", headers=headers)).status_code == 200
    assert (await client.get("/openapi.json", headers=headers)).status_code == 200
    shell = await client.get("/", headers=headers)
    for path in ("/redoc", "/docs/oauth2-redirect"):
        response = await client.get(path, headers=headers)
        assert b"redoc" not in response.content.lower() and b"oauth2" not in response.content
        if shell.status_code == 200:
            assert response.content == shell.content  # the app shell
        else:
            assert response.status_code == 404
