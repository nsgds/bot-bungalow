"""Request hardening ahead of the routes: the cross-site rules, the
request-body cap and the lone-surrogate guard.

The SSO cookie authenticates the browser, not the page driving it; without
the CSRF checks a hostile page could ride a logged-in session. The body cap
 bounds what any authenticated client can make the process buffer.
"""

import contextlib
import ipaddress
import re
from collections.abc import Awaitable, Callable, Collection, Mapping
from typing import Any, Literal

from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MUTATING_METHODS = frozenset({"POST", "PUT", "DELETE"})
ALLOWED_CONTENT_TYPES = frozenset({"application/json"})
# The two upload routes, the only ones taking a body other than JSON: the
# attachment upload (multipart/form-data, matched on method + exact path)
# and the project file upload (a raw application/octet-stream body). A
# hostile page's <form enctype="multipart/form-data"> is a request browsers
# send without a preflight, so every OTHER mutating route keeps rejecting
# both types. For an upload route the Sec-Fetch-Site rule alone is ONE gate
# with two known holes — a same-site sibling origin passes it, and a browser
# that omits the header is not checked at all — so the route gets a second
# gate in its place: ``UPLOAD_HEADER`` must be present with value
# ``UPLOAD_HEADER_VALUE``. A form cannot set a custom header (only script
# can, and cross-origin script needs a CORS preflight this app never
# grants), which is the same property the JSON rule rests on.
MULTIPART_ROUTES = frozenset({("POST", "/api/attachments")})
# The project file upload, and an encrypted project's attachment upload (raw,
# so no multipart parser ever spools its plaintext to a temporary file).
STREAM_ROUTE = re.compile(r"/api/projects/[^/]+/(?:files|attachments)")
# The hand edit's JSON body: a 1 MiB text with every character escaped as
# ``\u00XX`` is six times that; still capped before parsing.
TEXT_EDIT_ROUTE = re.compile(r"/api/projects/[^/]+/files/[^/]+/text")
TEXT_EDIT_BODY_MAX_BYTES = 6 * 1024 * 1024 + 64 * 1024
UPLOAD_HEADER = "x-bungalow-upload"
UPLOAD_HEADER_VALUE = "1"
UploadRoute = Literal["multipart", "stream"]
_UPLOAD_TYPES: dict[str, str] = {
    "multipart": "multipart/form-data",
    "stream": "application/octet-stream",
}


def upload_route(method: str, path: str) -> UploadRoute | None:
    """Which upload route ``method`` + ``path`` is, if either."""
    if (method, path) in MULTIPART_ROUTES:
        return "multipart"
    if method == "POST" and STREAM_ROUTE.fullmatch(path):
        return "stream"
    return None


def _content_type(headers: Mapping[str, str]) -> str:
    return headers.get("content-type", "").split(";", 1)[0].strip().lower()


def upload_kind(method: str, path: str, headers: Mapping[str, str]) -> UploadRoute | None:
    """The upload route's kind only when the request IS that upload: the
    route matches, the Content-Type is that route's own, and the upload
    header is present. Anything else at an upload route is an ordinary
    request (JSON-only, body-capped)."""
    route = upload_route(method, path)
    if route is None or _content_type(headers) != _UPLOAD_TYPES[route]:
        return None
    if headers.get(UPLOAD_HEADER, "").strip() != UPLOAD_HEADER_VALUE:
        return None
    return route


async def csrf_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Starlette ``http`` middleware, applied to every request.

    Both rules cover mutating methods (``MUTATING_METHODS``) only. GETs are
    exempt deliberately: a cross-site GET is a legitimate top-level navigation
    into the app, and the one GET-triggered write — the lazy user upsert in
    ``identity.resolve_identity`` — touches only the requester's
    own row, keyed on the proxy-injected uid a cross-site page doesn't choose:

    - ``Sec-Fetch-Site: cross-site`` → 403.
    - Content-Type must be in ``ALLOWED_CONTENT_TYPES`` (parameters like
      charset allowed) → 415 otherwise. Applies to bodyless DELETEs too:
      clients always send the header so the check stays dumb. The
      exceptions are the upload routes (``upload_route``), each of which
      must instead carry ``UPLOAD_HEADER: UPLOAD_HEADER_VALUE`` → 403
      "missing upload header" otherwise (the second gate described at
      ``MULTIPART_ROUTES``): ``multipart/form-data`` at the attachment
      upload (anything else there must be JSON), and at the project file
      upload ``application/octet-stream`` and nothing else → 415.
    """
    if request.method in MUTATING_METHODS:
        if request.headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
            return JSONResponse(status_code=403, content={"detail": "cross-site request rejected"})
        content_type = _content_type(request.headers)
        route = upload_route(request.method, request.url.path)
        if route == "stream" and content_type != _UPLOAD_TYPES["stream"]:
            return JSONResponse(
                status_code=415,
                content={"detail": "Content-Type must be application/octet-stream"},
            )
        if route is not None and content_type == _UPLOAD_TYPES[route]:
            if request.headers.get(UPLOAD_HEADER, "").strip() != UPLOAD_HEADER_VALUE:
                return JSONResponse(status_code=403, content={"detail": "missing upload header"})
        elif content_type not in ALLOWED_CONTENT_TYPES:
            return JSONResponse(
                status_code=415, content={"detail": "Content-Type must be application/json"}
            )
    return await call_next(request)


# --- the Host of a single-user install ----------------------------------


def host_name(value: str) -> str:
    """A Host header's name, without its port, brackets or trailing dot."""
    value = value.strip().lower()
    if value.startswith("["):
        return value[1:].partition("]")[0]
    return value.partition(":")[0].rstrip(".")


def listed_host(entry: str) -> str:
    """A ``BUNGALOW_ALLOWED_HOSTS`` entry as ``host_name`` reads a Host; an
    IPv6 address may come without its brackets."""
    try:
        return str(ipaddress.ip_address(entry.strip()))
    except ValueError:
        return host_name(entry)


def host_allowed(value: str, allowed: Collection[str]) -> bool:
    name = host_name(value)
    if name == "localhost" or name.endswith(".localhost") or name in allowed:
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


class HostMiddleware:
    """Outermost, in single-user mode, and in header mode once
    ``BUNGALOW_ALLOWED_HOSTS`` is set. A web page whose own name was
    re-pointed at this address (DNS rebinding) is same-origin with the app:
    in single-user mode every request is the admin, and in header mode
    without a proxy secret the page can write the identity headers itself.
    Such a request carries that name as its Host: only localhost, a bare
    address (which can't be re-pointed) and the listed names are answered."""

    def __init__(self, app: ASGIApp, *, allowed: Collection[str]) -> None:
        self.app = app
        self.allowed = frozenset(allowed)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            hosts = Headers(scope=scope).getlist("host")
            if len(hosts) != 1 or not host_allowed(hosts[0], self.allowed):
                response = JSONResponse(
                    status_code=403,
                    content={
                        "detail": {
                            "error": "host_not_allowed",
                            "message": "This address isn't allowed here. Use"
                            " localhost or the server's IP address, or add this name to"
                            " BUNGALOW_ALLOWED_HOSTS.",
                        }
                    },
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


# --- request-body cap ---------------------------------------------------

BODY_TOO_LARGE_DETAIL = "request body too large"


class BodyTooLarge(HTTPException):
    """Raised from inside the counted ``receive``. FastAPI re-raises an
    HTTPException coming out of ``request.body()`` untouched (anything else
    becomes a generic 400), so this surfaces as the ordinary 413 JSON
    response, security headers and cache rule included."""

    def __init__(self) -> None:
        super().__init__(status_code=413, detail=BODY_TOO_LARGE_DETAIL)


class BodyCapMiddleware:
    """Pure ASGI middleware — it has to wrap ``receive``, which the ``http``
    decorator style cannot. Every request body except an upload's
    (``upload_kind``: the right route, its own Content-Type and the upload
    header — the attachment upload counts its bytes against
    ``BUNGALOW_MAX_UPLOAD_MB``, the project file upload against its declared
    length, the per-file cap and the quota) is bounded at ``max_bytes``:

    - a declared Content-Length above the cap is refused before a byte is read;
    - otherwise the header decides nothing — bytes are counted as they arrive
      and the request fails with 413 the moment the count passes the cap, so
      a client declaring low still stops there.

    Pydantic's own length bounds run only after Starlette has buffered the
    whole body, which is why this sits in front of the routers.
    """

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if upload_kind(scope["method"], scope["path"], headers) is not None:
            await self.app(scope, receive, send)
            return
        cap = self.max_bytes
        if scope["method"] == "PUT" and TEXT_EDIT_ROUTE.fullmatch(scope["path"]):
            cap = max(cap, TEXT_EDIT_BODY_MAX_BYTES)
        declared = headers.get("content-length", "")
        if declared.isdigit() and int(declared) > cap:
            response = JSONResponse(status_code=413, content={"detail": BODY_TOO_LARGE_DETAIL})
            await response(scope, receive, send)
            return
        received = 0

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > cap:
                    raise BodyTooLarge
            return message

        await self.app(scope, counting_receive, send)


# --- lone surrogates ----------------------------------------------------

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")
UNSTORABLE_MESSAGE = "The request contains a character that can't be stored."


def holds_surrogate(value: Any) -> bool:
    """Whether any string in a decoded JSON value, keys included, holds a
    lone surrogate. Iterative: JSON nests as deep as its parser allows."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if _LONE_SURROGATE.search(item):
                return True
        elif isinstance(item, dict):
            stack.extend(item)
            stack.extend(item.values())
        elif isinstance(item, list | tuple):
            stack.extend(item)
    return False


async def refuse_surrogates(request: Request) -> None:
    """App-wide dependency, solved before any route's own parameters: a
    lone surrogate (what JSON's ``"\\ud800"`` decodes to) in a path or query
    value, or in any string of a JSON body, is 422 ``bad_character``.
    SQLite can't bind one, and a validation error echoing it can't be
    encoded — both bare 500s otherwise. Only a JSON body is read here (the
    upload routes' bodies are never JSON), and a route's own body is
    already buffered and parsed by then, so nothing is read twice."""
    values: list[Any] = [list(request.path_params.values()), request.query_params.multi_items()]
    if _content_type(request.headers) == "application/json":
        # Unparseable is the route's to refuse; a client gone has no answer to get.
        with contextlib.suppress(ValueError, RecursionError, ClientDisconnect):
            if await request.body():
                values.append(await request.json())
    if holds_surrogate(values):
        raise HTTPException(
            status_code=422, detail={"error": "bad_character", "message": UNSTORABLE_MESSAGE}
        )
