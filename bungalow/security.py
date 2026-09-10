"""Request hardening at the middleware layer: the cross-site rules and the
request-body cap.

The SSO cookie authenticates the browser, not the page driving it; without
the CSRF checks a hostile page could ride a logged-in session. The body cap
 bounds what any authenticated client can make the process buffer.
"""

from collections.abc import Awaitable, Callable

from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MUTATING_METHODS = frozenset({"POST", "PUT", "DELETE"})
ALLOWED_CONTENT_TYPES = frozenset({"application/json"})
# The one route that takes multipart/form-data, matched on method + exact
# path. A hostile page's <form enctype="multipart/form-data"> is a request
# browsers send without a preflight, so every OTHER mutating route keeps
# rejecting it. For the upload route the Sec-Fetch-Site rule alone is ONE
# gate with two known holes — a same-site sibling origin passes it, and a
# browser that omits the header is not checked at all — so the route gets a
# second gate in its place: ``UPLOAD_HEADER`` must be present with value
# ``UPLOAD_HEADER_VALUE``. A form cannot set a custom header (only script
# can, and cross-origin script needs a CORS preflight this app never
# grants), which is the same property the JSON rule rests on.
MULTIPART_ROUTES = frozenset({("POST", "/api/attachments")})
UPLOAD_HEADER = "x-bungalow-upload"
UPLOAD_HEADER_VALUE = "1"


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
      clients always send the header so the check stays dumb. The single
      exception is ``multipart/form-data`` at a ``MULTIPART_ROUTES`` entry
      (M2: the attachment upload), which instead must carry
      ``UPLOAD_HEADER: UPLOAD_HEADER_VALUE`` → 403 "missing upload header"
      otherwise (the second gate described at ``MULTIPART_ROUTES``).
    """
    if request.method in MUTATING_METHODS:
        if request.headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
            return JSONResponse(status_code=403, content={"detail": "cross-site request rejected"})
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        multipart_route = (request.method, request.url.path) in MULTIPART_ROUTES
        if content_type == "multipart/form-data" and multipart_route:
            if request.headers.get(UPLOAD_HEADER, "").strip() != UPLOAD_HEADER_VALUE:
                return JSONResponse(status_code=403, content={"detail": "missing upload header"})
        elif content_type not in ALLOWED_CONTENT_TYPES:
            return JSONResponse(
                status_code=415, content={"detail": "Content-Type must be application/json"}
            )
    return await call_next(request)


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
    decorator style cannot. Every request body except the multipart upload
    route's (``MULTIPART_ROUTES``; that route counts its own bytes against
    ``BUNGALOW_MAX_UPLOAD_MB``) is bounded at ``max_bytes``:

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
        if scope["type"] != "http" or (scope["method"], scope["path"]) in MULTIPART_ROUTES:
            await self.app(scope, receive, send)
            return
        declared = Headers(scope=scope).get("content-length", "")
        if declared.isdigit() and int(declared) > self.max_bytes:
            response = JSONResponse(status_code=413, content={"detail": BODY_TOO_LARGE_DETAIL})
            await response(scope, receive, send)
            return
        received = 0

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise BodyTooLarge
            return message

        await self.app(scope, counting_receive, send)
