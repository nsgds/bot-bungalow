"""The admin's disk page (``/admin/disk``): each person's space by mode, the
app-wide figures, the inactivity cleanups, the janitor on demand, Clear
preview cache, and the stray review while the janitor has paused itself.
The people's figures are sizes only, never a title or a file name; a
cleanup's preview adds how many of the chosen people's chats or projects
have had no interaction for the chosen number of days, and what that
frees. The arithmetic is ``bungalow.disk``'s; a cleanup deletes through
``bungalow.deletion``, the owners' own delete path, and reads nothing it
deletes.

Every route is ``AdminUser`` (403) and works in either mode: turning
Project Mode off first is how an admin stops new use before reclaiming
space. Bodies refuse unknown keys; every 409 is ``detail: {error,
message}`` (``changed`` adds ``figures``), a malformed body FastAPI's 422.

Locks: ``app.state.janitor_lock`` — the hourly sweep waits for it; every
action here takes it only when it is free, else 409 ``busy``, so no request
waits behind a long run. A cleanup also takes ``app.state.cleanup_lock``
(409 ``cleanup_running``, checked first) and holds both for its whole run,
so a sweep never meets blobs between their commit and their unlink. Each
action runs in a shielded task on its own connection that releases the
locks when it ends: a request that goes away never interrupts a batch
between its commit and its unlink. Shutdown waits for those tasks, bounded,
and a cleanup stops at its next batch boundary (``app.state.disk_stop``).
"""

import asyncio
import functools
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal

import aiosqlite
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator
from starlette.datastructures import State

from bungalow import attachments, deletion, disk, encryption, filestore, limits
from bungalow.db import DbConnection, connect, db_path
from bungalow.feed import feed
from bungalow.identity import AdminUser
from bungalow.log import logger
from bungalow.streamhub import WIND_DOWN_TIMEOUT_S, hub

router = APIRouter(prefix="/api/admin/disk")


BUSY = {"error": "busy", "message": "The cleanup is running; try again when it finishes."}
CLEANUP_RUNNING = {"error": "cleanup_running", "message": "A cleanup is already running."}
# Chats per Simple cleanup transaction; a Project cleanup takes one project
# per transaction. Each stays well inside the 5 s busy timeout users'
# writes wait on.
CHATS_PER_BATCH = 50


def _error(status: int, error: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": error, "message": message, **extra})


async def _take(lock: asyncio.Lock) -> bool:
    """Take ``lock`` only if it is free right now; never waits (a sweep
    woken for it and not yet running counts as holding it)."""
    if lock.locked():
        return False
    try:
        async with asyncio.timeout(0):
            await lock.acquire()
    except TimeoutError:
        return False
    return True


def _settled(
    tasks: set[asyncio.Task[Any]], held: Sequence[asyncio.Lock], task: asyncio.Task[Any]
) -> None:
    tasks.discard(task)
    for lock in reversed(held):
        lock.release()
    if not task.cancelled():
        task.exception()  # retrieved: the request may have gone away


async def _locked[T](
    state: State,
    locks: Sequence[tuple[asyncio.Lock, dict[str, str]]],
    work: Callable[[], Awaitable[T]],
) -> T:
    """Every lock checked, then taken, with no wait anywhere (409 with the
    first refusal's detail); ``work`` in a shielded task, in
    ``state.disk_tasks`` for shutdown to wait for, that releases them when
    it ends."""
    for lock, refusal in locks:
        if lock.locked():
            raise HTTPException(status_code=409, detail=refusal)
    held: list[asyncio.Lock] = []
    for lock, refusal in locks:
        if not await _take(lock):
            for taken in reversed(held):
                taken.release()
            raise HTTPException(status_code=409, detail=refusal)
        held.append(lock)
    task = asyncio.ensure_future(work())
    state.disk_tasks.add(task)
    task.add_done_callback(functools.partial(_settled, state.disk_tasks, held))
    return await asyncio.shield(task)


# --- the figures -----------------------------------------------------------------


@router.get("")
async def disk_figures(request: Request, identity: AdminUser, db: DbConnection) -> dict[str, Any]:
    """``{users: [{uid, username, simple_bytes, project_bytes}], total:
    {simple_bytes, project_bytes}, others, app: {data_free_bytes,
    min_free_bytes, low_disk, cache_bytes, copies_bytes, cache_measured_at,
    database_bytes, janitor_brake, strays}}`` — ``users`` only the people
    holding something (``disk.people``), ``others`` how many don't;
    ``cache_bytes`` the preview cache and ``copies_bytes`` the attachment
    copies (in no one's figure), both from the last sweep — ``copies_bytes``
    null until a sweep has measured them; ``strays`` is
    ``{files, bytes, all_files}`` from the last sweep while the janitor is
    paused, else null."""
    state = request.app.state
    data_dir = state.settings.data_dir
    users, others = await disk.people(db)
    report = await limits.effective(db, state.settings)
    min_free = report["limits"]["min_free_disk_mb"]["value"] * limits.MIB
    janitor = state.store_janitor
    strays = janitor["strays"]
    return {
        "users": users,
        "total": {
            "simple_bytes": sum(person["simple_bytes"] for person in users),
            "project_bytes": sum(person["project_bytes"] for person in users),
        },
        "others": others,
        "app": {
            "data_free_bytes": filestore.free_bytes(data_dir),
            "min_free_bytes": min_free,
            "low_disk": not filestore.disk_ok(data_dir, state.store_uploads, min_free),
            "cache_bytes": janitor["cache_bytes"],
            "copies_bytes": janitor["copies_bytes"],
            "cache_measured_at": janitor["cache_measured_at"],
            "database_bytes": disk.database_bytes(data_dir),
            "janitor_brake": janitor["brake"],
            "strays": dict(strays) if strays is not None else None,
        },
    }


# --- the cleanups ----------------------------------------------------------------


class _Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["simple", "project"]
    uids: list[StrictStr]

    @field_validator("uids")
    @classmethod
    def _deduplicated(cls, value: list[str]) -> list[str]:
        unique = list(dict.fromkeys(value))
        if not 1 <= len(unique) <= disk.UIDS_MAX:
            raise ValueError(f"choose 1-{disk.UIDS_MAX} people")
        return unique


class PreviewIn(_Selection):
    """``{mode, uids, days}``: no interaction in at least ``days`` days."""

    days: StrictInt = Field(ge=1, le=disk.DAYS_MAX)


class CleanupIn(_Selection):
    """``{mode, uids, cutoff, count}``: the cutoff and count the confirm
    showed. The cutoff is re-formatted on the way in (``disk.pinned_cutoff``)
    and only that form is compared."""

    cutoff: StrictStr = Field(max_length=64)
    count: StrictInt = Field(ge=0)

    @field_validator("cutoff")
    @classmethod
    def _pinned(cls, value: str) -> str:
        return disk.pinned_cutoff(value)


@router.post("/cleanup/preview")
async def cleanup_preview(body: PreviewIn, identity: AdminUser, db: DbConnection) -> dict[str, Any]:
    """``{cutoff, count, bytes, uids_matched}`` — what the cleanup would
    delete now (``disk.preview``); changes nothing. A POST only because the
    list of uids can outgrow a URL. Unknown uids are ignored."""
    return await disk.preview(db, body.mode, body.uids, disk.cutoff_for(body.days))


@router.post("/cleanup")
async def run_cleanup(body: CleanupIn, request: Request, identity: AdminUser) -> dict[str, int]:
    """Delete the selected people's idle chats (``simple``: Simple chats
    only) or idle projects (``project``: each with every chat and file in
    it), as the confirm showed them. 200 ``{deleted, kept_in_use,
    bytes_freed, preview_bytes}``. 422 for a cutoff that doesn't parse to a
    timezone-aware instant or is less than 24 hours old; 409
    ``cleanup_running`` / ``busy`` (the locks); 409 ``changed`` with
    ``figures`` (the preview's shape) when the set at the cutoff is larger
    than ``count`` — nothing is deleted.

    Work in use is kept and counted in ``kept_in_use``: a chat with a
    generation or a pre-flight, a project with such a chat or an upload in
    progress — at selection, and again inside each transaction. The rest
    are closed to the scheduler of automatic replies (nothing automatic
    starts in them meanwhile) and wound down concurrently under one bound,
    then deleted in short
    ``BEGIN IMMEDIATE`` transactions (``CHATS_PER_BATCH`` chats, or one
    project), each re-checking the cutoff, the owner and busy, committed —
    each owner's activity feed then hears what went — and then unlinked;
    forgotten by the scheduler once the run is over. A failure, or a
    shutdown stopping the run at a batch boundary, leaves the batches
    before it done."""
    state = request.app.state
    return await _locked(
        state,
        [(state.cleanup_lock, CLEANUP_RUNNING), (state.janitor_lock, BUSY)],
        functools.partial(_cleanup, state, body, identity.uid),
    )


def _project_busy(state: State, project_id: str, chat_ids: Sequence[str]) -> bool:
    if any(hub.busy(chat_id) for chat_id in chat_ids):
        return True
    return any(slot.project_id == project_id for slot in state.store_uploads.values())


async def _project_chats(
    conn: aiosqlite.Connection, project_ids: Sequence[str]
) -> dict[str, list[str]]:
    chats: dict[str, list[str]] = {project_id: [] for project_id in project_ids}
    for start in range(0, len(project_ids), filestore.BATCH_MAX):
        batch = project_ids[start : start + filestore.BATCH_MAX]
        async with conn.execute(
            "SELECT id, project_id FROM conversations"
            f" WHERE project_id IN ({','.join('?' * len(batch))})",
            batch,
        ) as cursor:
            for row in await cursor.fetchall():
                chats[row[1]].append(row[0])
    return chats


class _Tally:
    """What the committed batches did, for the answer and the log; ``left``
    what a shutdown stopped the run short of."""

    def __init__(self, mode: disk.Mode) -> None:
        self.mode = mode
        self.deleted = self.kept = self.bytes_freed = self.preview_bytes = 0
        self.attachments = self.blobs = self.left = 0

    def add(self, batch: deletion.Deleted, kept: int, freed: int, previews: int) -> None:
        self.deleted += batch.projects if self.mode == "project" else batch.chats
        self.kept += kept
        self.attachments += batch.attachments
        self.blobs += len(batch.blobs)
        self.bytes_freed += freed
        self.preview_bytes += previews


async def _cleanup(state: State, body: CleanupIn, admin_uid: str) -> dict[str, int]:
    data_dir = state.settings.data_dir
    tally = _Tally(body.mode)
    conn = await connect(db_path(data_dir))
    try:
        selected = await disk.idle(conn, body.mode, body.uids, body.cutoff)
        if len(selected) > body.count:
            figures = await disk.preview(conn, body.mode, body.uids, body.cutoff)
            raise _error(
                409,
                "changed",
                "More matches than the figures you confirmed.",
                figures=figures,
            )
        try:
            if body.mode == "simple":
                await _clean_chats(conn, state, body, selected, tally)
            else:
                await _clean_projects(conn, state, body, selected, tally)
        except BaseException as exc:
            logger.error(
                "admin cleanup failed mode=%s by=%s users=%d cutoff=%s deleted=%d kept=%d"
                " attachments=%d blobs=%d bytes=%d error=%s",
                body.mode,
                admin_uid,
                len(body.uids),
                body.cutoff,
                tally.deleted,
                tally.kept,
                tally.attachments,
                tally.blobs,
                tally.bytes_freed,
                type(exc).__name__,
            )
            raise
    finally:
        await conn.close()
    if tally.left:
        logger.warning(
            "admin cleanup stopped for shutdown mode=%s by=%s left=%d",
            body.mode,
            admin_uid,
            tally.left,
        )
    logger.info(
        "admin cleanup mode=%s by=%s users=%d cutoff=%s deleted=%d kept=%d attachments=%d"
        " blobs=%d bytes=%d",
        body.mode,
        admin_uid,
        len(body.uids),
        body.cutoff,
        tally.deleted,
        tally.kept,
        tally.attachments,
        tally.blobs,
        tally.bytes_freed,
    )
    return {
        "deleted": tally.deleted,
        "kept_in_use": tally.kept,
        "bytes_freed": tally.bytes_freed,
        "preview_bytes": tally.preview_bytes,
    }


def _stopping(state: State, tally: _Tally, left: int) -> bool:
    """Shutdown has begun: the run ends at this batch boundary."""
    if state.disk_stop.is_set():
        tally.left = left
        return True
    return False


async def _wind_down(chat_ids: Sequence[str]) -> None:
    await asyncio.gather(
        *(hub.wind_down(chat_id, timeout=WIND_DOWN_TIMEOUT_S) for chat_id in chat_ids)
    )


async def _batch(
    conn: aiosqlite.Connection,
    state: State,
    tally: _Tally,
    delete: Callable[[], Awaitable[tuple[deletion.Deleted, int]]],
    gone: list[Callable[[], None]],
) -> None:
    """One short transaction: ``delete`` (which re-checks what it deletes,
    says how much it kept and adds to ``gone`` what tells the feed), the
    commit, the feed told, then the unlink; counted only once committed."""
    gone.clear()
    await conn.execute("BEGIN IMMEDIATE")
    try:
        batch, kept = await delete()
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    for tell in gone:
        tell()
    freed, previews = await asyncio.to_thread(
        deletion.unlink_deleted, state.settings.data_dir, batch
    )
    tally.add(batch, kept, freed, previews)


async def _clean_chats(
    conn: aiosqlite.Connection,
    state: State,
    body: CleanupIn,
    selected: Sequence[tuple[str, str]],
    tally: _Tally,
) -> None:
    todo = [chat_id for chat_id, _ in selected if not hub.busy(chat_id)]
    tally.kept += len(selected) - len(todo)
    await _wind_down(todo)

    async def delete(chunk: Sequence[str]) -> tuple[deletion.Deleted, int]:
        owners: dict[str, list[str]] = {}
        kept = 0
        for chat_id, uid in await disk.idle(conn, "simple", body.uids, body.cutoff, chunk):
            if hub.busy(chat_id):
                kept += 1
            else:
                owners.setdefault(uid, []).append(chat_id)
        batch = deletion.Deleted()
        for uid, chat_ids in owners.items():
            batch.add(await deletion.delete_chat_rows(conn, uid, chat_ids))
            gone.append(functools.partial(feed.chats_gone, uid, chat_ids, None))
        return batch, kept

    gone: list[Callable[[], None]] = []
    for start in range(0, len(todo), CHATS_PER_BATCH):
        if _stopping(state, tally, len(todo) - start):
            break
        chunk = todo[start : start + CHATS_PER_BATCH]
        await _batch(conn, state, tally, functools.partial(delete, chunk), gone)


async def _clean_projects(
    conn: aiosqlite.Connection,
    state: State,
    body: CleanupIn,
    selected: Sequence[tuple[str, str]],
    tally: _Tally,
) -> None:
    chats = await _project_chats(conn, [project_id for project_id, _ in selected])
    todo = [
        project_id
        for project_id, _ in selected
        if not _project_busy(state, project_id, chats[project_id])
    ]
    tally.kept += len(selected) - len(todo)
    doomed = [chat_id for project_id in todo for chat_id in chats[project_id]]
    # Nothing automatic starts in them from now, and a delivery still in
    # its pre-flight there stops; forgotten once the run is over.
    state.scheduler.close(*todo, *doomed)
    try:
        for chat_id in doomed:
            hub.stop_preflights(chat_id, automatic_only=True, reason="delete")
        await _wind_down(doomed)
        await _delete_projects(conn, state, body, todo, tally)
    finally:
        state.scheduler.forget(*todo, *doomed)


async def _delete_projects(
    conn: aiosqlite.Connection,
    state: State,
    body: CleanupIn,
    todo: Sequence[str],
    tally: _Tally,
) -> None:
    """Each project in a short transaction of its own, re-checked there."""

    async def delete(project_id: str) -> tuple[deletion.Deleted, int]:
        still = await disk.idle(conn, "project", body.uids, body.cutoff, [project_id])
        if not still:
            return deletion.Deleted(), 0
        chat_ids = (await _project_chats(conn, [project_id]))[project_id]
        if _project_busy(state, project_id, chat_ids):
            return deletion.Deleted(), 1
        owner = still[0][1]
        gone.append(functools.partial(encryption.forget_project, project_id))
        gone.append(functools.partial(feed.project_gone, owner, project_id, chat_ids))
        return await deletion.delete_project_rows(conn, owner, project_id), 0

    gone: list[Callable[[], None]] = []
    for done, project_id in enumerate(todo):
        if _stopping(state, tally, len(todo) - done):
            break
        await _batch(conn, state, tally, functools.partial(delete, project_id), gone)


# --- the janitor on demand -------------------------------------------------------


@router.post("/janitor")
async def run_janitor_now(request: Request, identity: AdminUser) -> dict[str, Any]:
    """Run cleanup now: one janitor sweep (the hourly one's jobs) with the
    app's live ids and figures. ``{report, cache_bytes, paused}`` — the
    report is ``{unsent_uploads, partial_files, abandoned_uploads,
    strays_removed, strays_held, previews_removed, previews_evicted,
    copies_removed}``, each ``{count, bytes}``. 409 ``busy``."""
    state = request.app.state
    report = await _locked(
        state,
        [(state.janitor_lock, BUSY)],
        functools.partial(
            attachments._sweep_once,
            state.settings.data_dir,
            attachments.ORPHAN_TTL_S,
            state.store_live,
            state.store_janitor,
        ),
    )
    logger.info("admin janitor run by %s", identity.uid)
    janitor = state.store_janitor
    return {"report": report, "cache_bytes": janitor["cache_bytes"], "paused": janitor["brake"]}


@router.post("/cache/clear")
async def clear_preview_cache(request: Request, identity: AdminUser) -> dict[str, int]:
    """Clear preview cache: every rendition removed but a render in
    progress, then the cache measured afresh. ``{removed_bytes,
    cache_bytes}``. 409 ``busy``."""
    state = request.app.state
    result = await _locked(
        state,
        [(state.janitor_lock, BUSY)],
        functools.partial(
            filestore.clear_cache,
            state.settings.data_dir,
            lambda: frozenset(key[1] for key in list(state.renditions)),
            state.store_janitor,
        ),
    )
    logger.info(
        "admin preview cache cleared by %s: %d bytes removed",
        identity.uid,
        result["removed_bytes"],
    )
    return result


# --- the stray review ------------------------------------------------------------


async def _strays(
    conn: aiosqlite.Connection, state: State
) -> tuple[list[tuple[str, int]], dict[str, int]]:
    rowless, total, _ = await filestore.rowless_blobs(
        conn, state.settings.data_dir, frozenset(state.store_live), time.time()
    )
    figures = {"files": len(rowless), "bytes": sum(size for _, size in rowless), "all_files": total}
    return rowless, figures


@router.get("/strays")
async def stray_figures(request: Request, identity: AdminUser, db: DbConnection) -> dict[str, Any]:
    """``{paused, files, bytes, all_files}``: whether the janitor has paused
    itself, and the blob files no database row names (past the grace
    period, never one in flight), counted afresh — counts and sizes only."""
    state = request.app.state
    _, figures = await _strays(db, state)
    return {"paused": state.store_janitor["brake"], **figures}


class StraysIn(BaseModel):
    """``{files, bytes}``: the figures the confirm named."""

    model_config = ConfigDict(extra="forbid")

    files: StrictInt = Field(ge=0)
    bytes: StrictInt = Field(ge=0)


@router.post("/strays/delete")
async def remove_strays(body: StraysIn, request: Request, identity: AdminUser) -> dict[str, int]:
    """Remove the stray blob files while the janitor is paused, then re-run
    its store job so the pause reflects the result. ``{removed, bytes}``.
    409, in this order: ``not_paused``; ``all_strays`` when no stored file
    has a row (a lost or replaced database: restore it instead —
    ``python -m bungalow.filestore orphans --delete`` stays the deliberate
    way past this); ``changed`` with ``figures`` when the files counted
    afresh aren't the ones confirmed. 409 ``busy``."""
    state = request.app.state
    result = await _locked(
        state, [(state.janitor_lock, BUSY)], functools.partial(_remove_strays, state, body)
    )
    logger.info(
        "admin stray blobs removed by %s: %d file(s), %d bytes",
        identity.uid,
        result["removed"],
        result["bytes"],
    )
    return result


async def _remove_strays(state: State, body: StraysIn) -> dict[str, int]:
    if not state.store_janitor["brake"]:
        raise _error(
            409, "not_paused", "The hourly cleanup isn't paused, so there's nothing to review."
        )
    data_dir = state.settings.data_dir
    conn = await connect(db_path(data_dir))
    try:
        rowless, figures = await _strays(conn, state)
        async with conn.execute("SELECT EXISTS (SELECT 1 FROM file_blobs)") as cursor:
            empty = not (await cursor.fetchone())[0]
        if empty or len(rowless) == figures["all_files"]:
            raise _error(
                409,
                "all_strays",
                "No stored file has a database row: the database was lost or replaced."
                " Restore the matching database instead.",
            )
        if (figures["files"], figures["bytes"]) != (body.files, body.bytes):
            raise _error(
                409,
                "changed",
                "The files without a database row have changed.",
                figures=figures,
            )
        removed = await asyncio.to_thread(filestore.unlink_blobs_sized, data_dir, rowless)
        await filestore.sweep_store(conn, data_dir, state.store_live, state.store_janitor)
    finally:
        await conn.close()
    return {"removed": removed["count"], "bytes": removed["bytes"]}
