"""App factory: settings, migrations at startup, middleware, routers, SPA serving."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse

from bungalow import __version__, limits, security
from bungalow.attachments import run_janitor
from bungalow.config import Settings, load_settings
from bungalow.db import connect, db_path, run_migrations
from bungalow.log import configure_logging, logger

# ``settings`` is aliased: create_app's parameter of that name would shadow
# the module inside the factory.
from bungalow.routes import admin, attachments, conversations, me, models, prompts
from bungalow.routes import settings as settings_routes
from bungalow.streamhub import hub
from bungalow.upstream import make_client

# How long shutdown waits for stopped probes to store their partial results:
# the cancel closes the request at once and the store is milliseconds, and the
# whole budget (uvicorn's 3 s + this + the 5 s drain) must fit compose.yml's
# stop_grace_period.
PROBE_SHUTDOWN_WAIT_S = 5.0

# One static header set, API and SPA alike. The CSP permits what the built
# SPA needs — same-origin scripts/styles (the current bundle has no inline
# ones) and same-origin fetch/SSE via default-src — while img-src stays
# 'self' plus data: (no remote images; the markdown sanitizer lets an <img>
# through, so an inline data: image in a reply renders and a remote one
# does not), form-action 'none' blunts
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


# Shared browsers (the same rationale as the attachment route's, extended to every
# API body): a JSON response — a conversation, a draft, /api/me — must never
# land in a cache the next user of the same browser can read. Routes that set
# their own value (SSE's no-store, the attachment FileResponse) keep it; the
# SPA and its assets are outside /api/ and keep the M2 split below.
API_CACHE_CONTROL = "private, no-store"


async def api_cache_control_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """``Cache-Control: private, no-store`` on every ``/api/`` response that
    did not choose its own — routed, error paths and CSRF short-circuits
    alike (it wraps the CSRF middleware)."""
    response = await call_next(request)
    if request.url.path.startswith("/api/") and "cache-control" not in response.headers:
        response.headers["Cache-Control"] = API_CACHE_CONTROL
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
        # The orphan-upload janitor (startup sweep, then hourly) as a
        # lifespan task — it must run on an idle deployment too, so it cannot
        # be a request-time side effect. After migrations: it reads the
        # attachments table.
        app.state.janitor = asyncio.create_task(run_janitor(resolved.data_dir))
        # M8.10: the caps in force (primes the send gate's budget) and the
        # envelope check — below it the fixed costs of decodes, renders and
        # upload reads leave sends nothing, whatever the caps say.
        conn = await connect(db_path(resolved.data_dir))
        try:
            report = await limits.effective(conn, resolved)
        finally:
            await conn.close()
        limit = report["memory"]["limit_bytes"]
        upload_mb = report["limits"]["max_upload_mb"]["value"]
        if not limits.envelope_fits(limit, upload_mb):
            logger.warning(
                "memory limit %d MiB (%s) leaves sends %d MiB after the ~%d MiB the image"
                " decodes, PDF renders and %d MB upload reads can need at once; expect"
                " kills under load — 2 GiB is the minimum",
                limit // limits.MIB,
                report["memory"]["source"],
                report["memory"]["send_budget_bytes"] // limits.MIB,
                limits.fixed_envelope(upload_mb) // limits.MIB,
                upload_mb,
            )
        else:
            logger.info(
                "memory limit %d MiB (%s): send budget %d MiB at a %d MB upload cap",
                limit // limits.MIB,
                report["memory"]["source"],
                report["memory"]["send_budget_bytes"] // limits.MIB,
                upload_mb,
            )
        logger.info(
            "startup data_dir=%s single_user_mode=%s",
            resolved.data_dir,
            resolved.single_user is not None,
        )
        yield
        # Shutdown order: the janitor goes FIRST. It is a DB writer with no
        # settlement protocol of its own (a sweep mid-unlink at process exit
        # leaves a row-less file at worst), it does not use the http client,
        # and stopping it costs microseconds — so the bounded drain below
        # keeps its whole budget and runs with the generations as the only
        # remaining writers. A janitor that somehow died must not abort the
        # drain either.
        app.state.janitor.cancel()
        try:
            await app.state.janitor
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 — the drain below must still run
            logger.error("attachment janitor ended abnormally: %s", type(exc).__name__)
        # Drain in-flight generations BEFORE closing the
        # client they stream through — each gets the same rollback-to-draft
        # as a user Cancel (bounded total wait), so a restart mid-generation
        # returns the interrupted turn to the composer instead of stranding
        # an unanswered user message. Reachability caveat: uvicorn only enters
        # this shutdown half once client connections close, so the Dockerfile's
        # --timeout-graceful-shutdown bounds that wait (attached clients miss
        # the terminal event and refetch).
        # Context probes are stopped like a user's Cancel would: each lands
        # with what it measured so far (a restart mid-prefill keeps the
        # accepted sizes, marked stopped early) — bounded, before the client
        # they stream through closes.
        runs = list(app.state.probe_runs.values())
        for run in runs:
            run["cancel"].set()
        if runs:
            await asyncio.wait([run["task"] for run in runs], timeout=PROBE_SHUTDOWN_WAIT_S)
        await hub.drain()
        await app.state.http.aclose()

    app = FastAPI(title="Bot Bungalow", version=__version__, lifespan=lifespan)
    app.state.settings = resolved
    # M3 audit fix: the per-user decode gates of routes.attachments live on
    # the app (one app per loop, in production and under test), populated
    # lazily by the upload route.
    app.state.decode_gates = {}
    app.state.upload_slots = {}
    # Per-step progress of the configuration wizards running RIGHT NOW,
    # keyed (endpoint_id, model), written by the wizard route and polled by
    # its GET twin. Since M4 also the in-flight registry the context probe
    # claims under (endpoint_id, model, "measure-context") -> True, and both
    # admin routes 409 off either key (routes.admin._claim_in_flight).
    # In-process like the stream hub, and deliberately not persisted: it
    # describes a run in flight, not a result.
    app.state.wizard_progress = {}
    # When each in-flight run started, keyed like wizard_progress.
    app.state.run_started_at = {}
    # The context probes running RIGHT NOW: key -> {task, cancel}, so the
    # DELETE twin can stop one and shutdown can stop them all. In-process,
    # like the rest.
    app.state.probe_runs = {}

    # Registration order matters: the last-added middleware runs outermost.
    # The body cap goes in first, innermost, so its 413s ride out
    # through the cache rule and the security headers exactly as the CSRF
    # 403/415 short-circuits do.
    app.add_middleware(security.BodyCapMiddleware, max_bytes=resolved.max_body_kb * 1024)
    app.middleware("http")(security.csrf_middleware)
    app.middleware("http")(api_cache_control_middleware)
    app.middleware("http")(security_headers_middleware)

    app.include_router(me.router)
    app.include_router(models.router)
    app.include_router(conversations.router)
    app.include_router(attachments.router)
    app.include_router(prompts.router)
    app.include_router(settings_routes.router)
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
