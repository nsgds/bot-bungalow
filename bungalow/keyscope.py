"""Each request's project keys: opened before routing, released after the
response body has been sent (streams included). Also the two HTTP rules of
encrypted projects: a key cookie is accepted on /api/ only from the app's
own pages, and a cookie whose unlock is gone is cleared."""

import json

from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from bungalow import keyring

ALLOWED_SITES = {"same-origin", "none"}
BACKGROUND_HEADER = "x-bungalow-background"


def clear_cookie(project_id: str) -> str:
    return (
        f"{keyring.COOKIE_PREFIX}{project_id}=; Max-Age=0; Path=/; Secure; HttpOnly;"
        " SameSite=Strict"
    )


def set_cookie(project_id: str, value: str) -> str:
    return f"{keyring.COOKIE_PREFIX}{project_id}={value}; Path=/; Secure; HttpOnly; SameSite=Strict"


def has_key_cookie(cookies: dict[str, str]) -> bool:
    return any(name.startswith(keyring.COOKIE_PREFIX) for name in cookies)


def refreshes(background: str | None) -> bool:
    """A request a person's action caused: anything the page didn't mark background."""
    return background != "1"


class KeyScopeMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        conn = HTTPConnection(scope)
        if scope["path"].startswith("/api/") and has_key_cookie(conn.cookies):
            site = conn.headers.get("sec-fetch-site")
            if site is not None and site not in ALLOWED_SITES:
                body = json.dumps({"detail": "cross_site_key"}).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        token = keyring.open_scope()
        keys = keyring.current()

        async def send_with_clears(message: Message) -> None:
            if message["type"] == "http.response.start" and keys is not None and keys.stale:
                headers = list(message.get("headers", []))
                for project_id in sorted(keys.stale):
                    headers.append((b"set-cookie", clear_cookie(project_id).encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_clears)
        finally:
            keyring.close_scope(token)
