"""App factory: settings, migrations at startup, middleware, routers, SPA serving."""

import asyncio
import re
import sqlite3
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse

from bungalow import (
    __version__,
    codec,
    crypto,
    deletion,
    diskfull,
    filestore,
    keyring,
    limits,
    mail,
    security,
    tools,
    turns,
)
from bungalow.attachments import drop_tool_orphans, janitor_state, run_janitor
from bungalow.blobcrypt import DamagedFile
from bungalow.config import Settings, load_settings, outside_volume
from bungalow.db import connect, db_path, run_migrations
from bungalow.diskfull import disk_full
from bungalow.feed import feed
from bungalow.keyring import ProjectLocked
from bungalow.keyscope import KeyScopeMiddleware
from bungalow.log import configure_logging, logger

# ``settings`` is aliased: create_app's parameter of that name would shadow
# the module inside the factory.
from bungalow.routes import (
    admin,
    admin_disk,
    attachments,
    conversations,
    files,
    me,
    models,
    projects,
    prompts,
    proposals,
)
from bungalow.routes import feed as feed_routes
from bungalow.routes import mail as mail_routes
from bungalow.routes import settings as settings_routes
from bungalow.scheduler import Scheduler
from bungalow.streamhub import WIND_DOWN_TIMEOUT_S, hub
from bungalow.upstream import make_client

# How long shutdown waits for stopped probes to store their partial results:
# the cancel closes the request at once and the store is milliseconds, and the
# whole budget (uvicorn's 3 s + this + the 5 s drain) must fit compose.yml's
# stop_grace_period.
PROBE_SHUTDOWN_WAIT_S = 5.0
SETTLE_AGAIN_S = 30.0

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


# The one named exception: a project file's static preview
# (``routes.files.version_preview``), a page or drawing framed by the app.
# Nothing it serves may run, fetch, submit or navigate — ``sandbox`` gives it
# an opaque origin with no scripts, ``default-src 'none'`` refuses every load
# but inline CSS and data: images and fonts — and only the app may frame it.
# The hints, frame navigations and link clicks a browser starts before any
# policy check are the route's to stop: it renames their tags
# (``neutralise_hint_tags``).
PREVIEW_ROUTE = re.compile(r"/api/projects/[^/]+/files/[^/]+/versions/[^/]+/preview")
PREVIEW_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:;"
        " font-src data:; form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "SAMEORIGIN",
    "X-DNS-Prefetch-Control": "off",
}


async def security_headers_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Outermost app middleware: the headers ride every response this stack
    produces — routed responses, HTTPException error paths (Starlette's
    ExceptionMiddleware sits inside this stack), and the CSRF short-circuits.
    The one path around it: an exception escaping to the outermost
    server-error handler yields a bare 500 without them. Static by design —
    a header a route chooses is a header that silently goes missing — with
    one named exception, decided here on the method and path alone and set
    by no route: a GET matching ``PREVIEW_ROUTE`` gets ``PREVIEW_HEADERS``
    instead, its error bodies included. It fails closed: a path the pattern
    misses gets the app's set, whose ``frame-ancestors 'none'`` refuses the
    frame and ``style-src 'self'`` drops inline CSS — a broken preview,
    never a weaker one."""
    response = await call_next(request)
    preview = request.method == "GET" and PREVIEW_ROUTE.fullmatch(request.url.path)
    response.headers.update(PREVIEW_HEADERS if preview else SECURITY_HEADERS)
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


# Bodies that carry a password: a validation error never echoes them.
PASSWORD_ROUTE = re.compile(r"/api/projects(/[^/]+/(unlock|password))?")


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
    automatic: bool = True,
) -> FastAPI:
    """Build the application. ``transport`` is test injection: it becomes the
    transport of the shared upstream client on ``app.state.http``;
    ``automatic`` False leaves the scheduler of automatic replies unstarted
    (``app.state.scheduler`` stays, idle), for suites about what a person
    does by hand."""
    configure_logging()
    resolved = settings if settings is not None else load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        resolved.data_dir.mkdir(parents=True, exist_ok=True)
        crypto.self_check()
        # The database's integrity check runs there; a failure is logged
        # and shown on the admin page, and the app starts anyway.
        try:
            app.state.integrity = await run_migrations(db_path(resolved.data_dir))
        except Exception as exc:
            if disk_full(exc, resolved.data_dir):
                logger.error(
                    "the disk holding %s is full and the database can't be opened or updated:"
                    " free some space and start again",
                    resolved.data_dir,
                )
            raise
        # Open for as long as the app runs: the last connection to close takes
        # the -wal and -shm files with it, and on a full disk the next request
        # couldn't make them again, not even to read.
        app.state.keeper = await connect(db_path(resolved.data_dir))
        async with app.state.keeper.execute("SELECT 1 FROM users LIMIT 1") as cursor:
            await cursor.fetchone()
        # A turn a hard kill left half-written goes back to its draft before
        # anything is served; nothing is live yet to be mistaken for one.
        # Then the tool pictures' invariant: none may outlive its tool row.
        # A turn that fails to go back is left for its chat's next pre-flight
        # sweep, the others still go; a sweep that fails whole is never a
        # reason not to start.
        # Then automatic replies wait for the person: every chain with work
        # waiting pauses (``restart``; nothing resumes on its own) — work a
        # turn the sweep couldn't take back still carries included, so the
        # later sweep that puts it back starts nothing — and mail a turn no
        # sweep could take back sent is withdrawn, before anything can
        # dispatch.
        async def settle() -> None:
            conn = await connect(db_path(resolved.data_dir))
            try:
                await codec.load(conn)
                try:
                    await turns.sweep_unfinished(conn, resolved.data_dir)
                except Exception as exc:  # noqa: BLE001 — logged by type; retried per chat
                    logger.error("unfinished turns not swept at startup: %s", type(exc).__name__)
                    if conn.in_transaction:
                        await conn.rollback()
                await drop_tool_orphans(conn, resolved.data_dir)
                await deletion.sweep_removed_endpoints(conn)
                paused = await mail.pause_waiting(conn, "restart", delivered=True)
                orphaned = await mail.withdraw_orphaned(conn)
                await conn.commit()
                if paused or orphaned:
                    logger.info(
                        "automatic replies paused by the restart: chains=%d; unsent mail"
                        " withdrawn=%d",
                        len(paused),
                        len(orphaned),
                    )
            finally:
                await conn.close()

        # On a full disk the app starts to be read; the automatic replies
        # don't, since their pause couldn't be written. Tried again until it
        # can be, and only then may anything dispatch.
        async def settle_later() -> None:
            while app.state.start_unfinished:
                await asyncio.sleep(SETTLE_AGAIN_S)
                try:
                    await settle()
                except Exception as exc:  # noqa: BLE001 — logged by type; tried again
                    logger.error("the start is still unfinished: %s", type(exc).__name__)
                    continue
                app.state.start_unfinished = False
                logger.info("the start is finished: the disk has room again")
                if automatic:
                    app.state.scheduler.start()

        app.state.start_unfinished = False
        try:
            await settle()
        except Exception as exc:
            if not disk_full(exc, resolved.data_dir):
                raise
            app.state.start_unfinished = True
            logger.error(
                "the disk holding %s is full: chats can be read, nothing can be saved, and"
                " automatic replies wait",
                resolved.data_dir,
            )
        app.state.http = make_client(resolved, transport=transport)
        # The janitor (startup sweep, then hourly) as a lifespan task — it
        # must run on an idle deployment too, so it cannot be a request-time
        # side effect. After migrations: it reads the attachments and
        # file-store tables. It never touches an id in store_live, it
        # reports its brake and the cache size into store_janitor, and each
        # sweep waits for janitor_lock.
        app.state.janitor = asyncio.create_task(
            run_janitor(
                resolved.data_dir,
                live=app.state.store_live,
                state=app.state.store_janitor,
                lock=app.state.janitor_lock,
            )
        )
        app.state.key_sweeper = asyncio.create_task(keyring.run_sweeper())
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
                " decodes, PDF renders, a password derivation and %d MB upload reads can"
                " need at once; expect"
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
        app.state.outside_volume = outside_volume(resolved.data_dir)
        if app.state.outside_volume:
            logger.error(
                "%s is not on a volume: everything in it is DELETED when this container is"
                " recreated, which an upgrade does. Copy it out first (docker cp)",
                resolved.data_dir.resolve(),
            )
        if resolved.single_user is None and not (resolved.proxy_secret or resolved.allowed_hosts):
            logger.warning(
                "neither BUNGALOW_PROXY_SECRET nor BUNGALOW_ALLOWED_HOSTS is set: anyone, or any"
                " web page, that can reach this port directly can be any user"
            )
        logger.info(
            "startup data_dir=%s single_user_mode=%s",
            resolved.data_dir,
            resolved.single_user is not None,
        )
        logger.info(
            "measurement arms: %s",
            " ".join(f"{name}={value}" for name, value in tools.ARMS.items()),
        )
        # Last: it reads the store and streams through the upstream client.
        settling = None
        if app.state.start_unfinished:
            settling = asyncio.create_task(settle_later())
        elif automatic:
            app.state.scheduler.start()
        # The shutdown half runs however the served part ends (a suite that
        # fails inside it included), so nothing is left writing.
        try:
            yield
        finally:
            # Shutdown order: the janitor goes FIRST. It is a DB writer with no
            # settlement protocol of its own (a sweep mid-unlink at process exit
            # leaves a row-less file at worst), it does not use the http client,
            # and stopping it costs microseconds — so the bounded drain below
            # keeps its whole budget and runs with the generations and any
            # disk-page action winding down as the only remaining writers. A
            # janitor that somehow died must not abort the drain either.
            if settling is not None:
                settling.cancel()
                with suppress(asyncio.CancelledError):
                    await settling
            app.state.key_sweeper.cancel()
            with suppress(asyncio.CancelledError):
                await app.state.key_sweeper
            app.state.janitor.cancel()
            try:
                await app.state.janitor
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 — the drain below must still run
                logger.error("attachment janitor ended abnormally: %s", type(exc).__name__)
            # Then the scheduler: no new automatic turn, the pre-flights stopped;
            # the running turns are left to the drain (it never cancels them).
            app.state.scheduler.stop()
            # A disk-page action still running is told to stop (a cleanup ends
            # at its next batch boundary) and waited for below, never cancelled.
            app.state.disk_stop.set()
            # Preview renders are derived work: cancelled (which kills a PDF
            # render's child) and waited for alongside the rest below.
            renders = list(app.state.renditions.values())
            for task in renders:
                task.cancel()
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
            # Store uploads still committing and disk-page actions get their
            # bounded waits alongside the probes', not after them: a finalize or
            # a cleanup's batch is milliseconds unless the write lock is
            # contended, and the bounds share the grace period.
            runs = list(app.state.probe_runs.values())
            for run in runs:
                run["cancel"].set()
            waits = []
            if runs:
                waits.append(
                    asyncio.wait([run["task"] for run in runs], timeout=PROBE_SHUTDOWN_WAIT_S)
                )
            if app.state.finalizers:
                waits.append(
                    asyncio.wait(
                        list(app.state.finalizers), timeout=filestore.FINALIZE_WIND_DOWN_S
                    )
                )
            if renders:
                waits.append(asyncio.wait(renders, timeout=filestore.FINALIZE_WIND_DOWN_S))
            if app.state.disk_tasks:
                waits.append(
                    asyncio.wait(
                        list(app.state.disk_tasks), timeout=filestore.FINALIZE_WIND_DOWN_S
                    )
                )
            if waits:
                await asyncio.gather(*waits)
            # Open activity feeds end here (uvicorn has already waited on them).
            feed.close()
            # The deliveries end with their turns, inside the drain's own bound:
            # an automatic turn drained puts its mail back, its chain paused.
            await asyncio.gather(hub.drain(), app.state.scheduler.wait(WIND_DOWN_TIMEOUT_S))
            # The drained turns' last refreshes found no stream to tell; a
            # re-read under way closes its connection.
            await feed.settled(timeout=1.0)
            await app.state.keeper.close()
            await app.state.http.aclose()

    # The surrogate guard runs before every route's own parameters.
    app = FastAPI(
        title="Bot Bungalow",
        version=__version__,
        lifespan=lifespan,
        dependencies=[Depends(security.refuse_surrogates)],
        # The API's description is /openapi.json alone: the page FastAPI makes
        # of it loads its scripts from a CDN, which the app's own CSP refuses.
        docs_url=None,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
    )
    app.state.settings = resolved
    # M3 audit fix: the per-user decode gates of routes.attachments live on
    # the app (one app per loop, in production and under test), populated
    # lazily by the upload route.
    app.state.decode_gates = {}
    app.state.upload_slots = {}
    app.state.people_seen = {}
    app.state.people_unwritten = float("-inf")
    app.state.disk_full_said = float("-inf")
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
    app.state.wizard_tasks = {}
    # The project file store (routes.files), in-process like the rest: the
    # upload in flight per uid (filestore.UploadSlot — the disk reckoning
    # reserves what each still has to write); the 32-hex ids of live .part
    # files and just-renamed blobs, which the janitor never touches; the
    # finalize tasks shutdown waits for; the preview renders in flight,
    # keyed by blob, so every viewer of one awaits the same task; and the
    # janitor's figures for the admin page, beside the preview cache's
    # running size the preview routes keep against its budget.
    app.state.store_uploads = {}
    app.state.store_live = set()
    app.state.finalizers = set()
    app.state.renditions = {}
    app.state.store_janitor = janitor_state()
    # The hourly sweep waits for janitor_lock; the admin's disk actions
    # (routes.admin_disk) take it only when it is free, and a cleanup holds
    # cleanup_lock too, for its whole run. Those actions run as disk_tasks,
    # which shutdown waits for after setting disk_stop.
    app.state.janitor_lock = asyncio.Lock()
    app.state.cleanup_lock = asyncio.Lock()
    app.state.disk_tasks = set()
    app.state.disk_stop = asyncio.Event()
    # The automatic replies between a project's chats (bungalow.scheduler),
    # started by the lifespan; in-process, like the stream hub.
    app.state.scheduler = Scheduler(app)

    # Registration order matters: the last-added middleware runs outermost.
    # The body cap goes in first, innermost, so its 413s ride out
    # through the cache rule and the security headers exactly as the CSRF
    # 403/415 short-circuits do.
    @app.exception_handler(RequestValidationError)
    async def validation_failed(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = exc.errors()
        if PASSWORD_ROUTE.fullmatch(request.url.path):
            errors = [{k: v for k, v in e.items() if k not in ("input", "ctx")} for e in errors]
        # Nor an API key, sent back to be shown or logged somewhere.
        errors = [
            {k: v for k, v in e.items() if k not in ("input", "ctx")}
            if "api_key" in e.get("loc", ())
            else e
            for e in errors
        ]
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})

    @app.exception_handler(ProjectLocked)
    async def project_locked(_request: Request, exc: ProjectLocked) -> JSONResponse:
        return JSONResponse(
            status_code=423, content={"detail": "project_locked", "project_id": exc.project_id}
        )

    async def out_of_disk(_request: Request, exc: Exception) -> JSONResponse:
        if not disk_full(exc, resolved.data_dir):
            raise exc
        # Once a minute: every save of every open page meets it.
        now = time.monotonic()
        if now - app.state.disk_full_said > 60:
            app.state.disk_full_said = now
            logger.error("requests meet a full disk: %s", type(exc).__name__)
        return JSONResponse(status_code=507, content={"detail": diskfull.detail()})

    # Where a file is served as it is: the routes that can say more, do.
    @app.exception_handler(DamagedFile)
    async def damaged(_request: Request, exc: DamagedFile) -> JSONResponse:
        logger.error("a stored file doesn't open: %s", exc)
        message = "This file's stored copy is damaged and can't be opened."
        return JSONResponse(
            status_code=422, content={"detail": {"error": "damaged", "message": message}}
        )

    app.add_exception_handler(sqlite3.Error, out_of_disk)
    app.add_exception_handler(OSError, out_of_disk)

    app.add_middleware(KeyScopeMiddleware)
    app.add_middleware(security.BodyCapMiddleware, max_bytes=resolved.max_body_kb * 1024)
    app.middleware("http")(security.csrf_middleware)
    app.middleware("http")(api_cache_control_middleware)
    app.middleware("http")(security_headers_middleware)
    if resolved.single_user is not None or resolved.allowed_hosts:
        app.add_middleware(security.HostMiddleware, allowed=resolved.allowed_hosts)

    app.include_router(me.router)
    app.include_router(models.router)
    app.include_router(conversations.router)
    app.include_router(proposals.router)
    # Before the projects router: /api/projects/activity is not a project id.
    app.include_router(feed_routes.router)
    app.include_router(projects.router)
    app.include_router(files.router)
    app.include_router(mail_routes.router)
    app.include_router(attachments.router)
    app.include_router(prompts.router)
    app.include_router(settings_routes.router)
    app.include_router(admin.router)
    app.include_router(admin_disk.router)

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
