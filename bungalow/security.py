"""Cross-site request hardening.

The SSO cookie authenticates the browser, not the page driving it; without
these checks a hostile page could ride a logged-in session.
"""

from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from fastapi.responses import JSONResponse

MUTATING_METHODS = frozenset({"POST", "PUT", "DELETE"})
# The multipart-upload exception (M2) is one more entry here.
ALLOWED_CONTENT_TYPES = frozenset({"application/json"})


async def csrf_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Starlette ``http`` middleware, applied to every request.

    Both rules cover mutating methods (``MUTATING_METHODS``) only. GETs are
    exempt deliberately: a cross-site GET is a legitimate top-level navigation
    into the app, and the one GET-triggered write — the lazy user upsert in
    ``identity.resolve_identity`` (audit §3) — touches only the requester's
    own row, keyed on the proxy-injected uid a cross-site page doesn't choose:

    - ``Sec-Fetch-Site: cross-site`` → 403.
    - Content-Type must be in ``ALLOWED_CONTENT_TYPES`` (parameters like
      charset allowed) → 415 otherwise. Applies to bodyless DELETEs too:
      clients always send the header so the check stays dumb.
    """
    if request.method in MUTATING_METHODS:
        if request.headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
            return JSONResponse(status_code=403, content={"detail": "cross-site request rejected"})
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type not in ALLOWED_CONTENT_TYPES:
            return JSONResponse(
                status_code=415, content={"detail": "Content-Type must be application/json"}
            )
    return await call_next(request)
