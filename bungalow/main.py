"""App factory: settings, migrations at startup, middleware, routers, SPA serving."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse

from bungalow import __version__, security
from bungalow.config import Settings, load_settings
from bungalow.db import db_path, run_migrations
from bungalow.log import configure_logging, logger
from bungalow.routes import admin, conversations, me, models
from bungalow.streamhub import hub
from bungalow.upstream import make_client

# M1.9 (audit D6, backend half): one static header set, API and SPA alike.
# The CSP permits what the built SPA needs — same-origin scripts/styles (the
# current bundle has no inline ones) and same-origin fetch/SSE via
# default-src — while img-src stays 'self' plus data: (no remote images;
# data: is the M2 vision-preview carrier), form-action 'none' blunts
# injected-form phishing behind the tightened DOMPurify profile, and
# frame-ancestors 'none' + X-Frame-Options DENY refuse framing.
SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
}


async def security_headers_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Outermost app middleware: the headers ride every response this stack
    produces — routed responses, HTTPException error paths (Starlette's
    ExceptionMiddleware sits inside this stack), and the CSRF short-circuits.
    The one path around it: an exception escaping to the outermost
    server-error handler yields a bare 500 without them. Static and
    unconditional by design — a header that depends on the route is a header
    that silently goes missing."""
    response = await call_next(request)
    response.headers.update(SECURITY_HEADERS)
    return response


def _static_dir() -> Path | None:
    # cwd-relative covers the container (WORKDIR /app) and repo-root dev runs;
    # package-relative covers editable installs run from elsewhere.
    for candidate in (
        Path.cwd() / "web" / "dist",
        Path(__file__).resolve().parent.parent / "web" / "dist",
    ):
        if (candidate / "index.html").is_file():
            return candidate
    return None


def create_app(
    settings: Settings | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Build the application. ``transport`` is test injection: it becomes the
    transport of the shared upstream client on ``app.state.http``."""
    configure_logging()
    resolved = settings if settings is not None else load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        resolved.data_dir.mkdir(parents=True, exist_ok=True)
        await run_migrations(db_path(resolved.data_dir))
        app.state.http = make_client(resolved, transport=transport)
        logger.info(
            "startup data_dir=%s single_user_mode=%s",
            resolved.data_dir,
            resolved.single_user is not None,
        )
        yield
        # M1.9 (audit D8): drain in-flight generations BEFORE closing the
        # client they stream through — each gets the same rollback-to-draft
        # as a user Cancel (bounded total wait), so a restart mid-generation
        # returns the interrupted turn to the composer instead of stranding
        # an unanswered user message. Reachability caveat: uvicorn only enters
        # this shutdown half once client connections close, so the Dockerfile's
        # --timeout-graceful-shutdown bounds that wait (attached clients miss
        # the terminal event and refetch).
        await hub.drain()
        await app.state.http.aclose()

    app = FastAPI(title="Bot Bungalow", version=__version__, lifespan=lifespan)
    app.state.settings = resolved

    # Registration order matters: the last-added middleware runs outermost,
    # so the security headers wrap even the CSRF 403/415 short-circuits.
    app.middleware("http")(security.csrf_middleware)
    app.middleware("http")(security_headers_middleware)

    app.include_router(me.router)
    app.include_router(models.router)
    app.include_router(conversations.router)
    app.include_router(admin.router)

    dist = _static_dir()
    if dist is not None:
        root = dist.resolve()

        @app.get("/{path:path}", include_in_schema=False)
        async def spa(path: str) -> FileResponse:
            # Registered after the API routers; unmatched /api paths must stay 404.
            if path.startswith("api/"):
                raise HTTPException(status_code=404)
            candidate = (root / path).resolve()
            if path and candidate.is_file() and candidate.is_relative_to(root):
                # Vite content-hashes everything under assets/, so those are
                # immutable; every other file (index.html, favicon.svg) keeps a
                # stable name and must revalidate, or a deploy serves the old
                # bundle until the browser's heuristic freshness expires.
                cache = (
                    "public, max-age=31536000, immutable"
                    if path.startswith("assets/")
                    else "no-cache"
                )
                return FileResponse(candidate, headers={"Cache-Control": cache})
            return FileResponse(root / "index.html", headers={"Cache-Control": "no-cache"})

    return app
