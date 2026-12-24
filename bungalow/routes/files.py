"""The project file store's HTTP surface (M9.2a, M9.4): the streamed
upload, the person's storage figures, folders, one folder's listing and the
project's every folder (the move picker's tree), the dry-run check a drop is
planned with, rename, moving and deleting one entry or many
(with the summary a confirm shows), versions (History, restore, delete one or
all older ones), attaching a version to a message in one of the project's
chats, download, the text, image and PDF previews, and a page's or
drawing's static preview. Storage, names, readers, the disk reckoning, the
transaction bodies of writes and deletes and the preview cache live in
``bungalow.filestore``; attachment pictures in ``bungalow.copies``.

Isolation: every route resolves the project through
``projects.owned_project`` and every entry through ``projects.owned_entry``
— another user's project or folder is the same 404 as a missing one.
Structured errors are ``detail: {error, message, …}`` with ``message`` a
sentence to show; 404s keep plain string details. While Project Mode is off
every route here, ``/api/storage`` included, is 403 ``project_mode_off``,
checked right after identity (``modes.require_project_mode``).
"""

import asyncio
import contextlib
import functools
import hashlib
import math
import re
import shutil
import sqlite3
import threading
import urllib.parse
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import AfterValidator, BaseModel, Field
from starlette.datastructures import State
from starlette.requests import ClientDisconnect

from bungalow import (
    attachments,
    blobcrypt,
    codec,
    copies,
    filestore,
    gates,
    keyring,
    limits,
    modes,
    pdf,
    projects,
    sendgate,
    serving,
    upstream,
)
from bungalow.db import DbConnection, connect, db_path
from bungalow.filestore import MIB, InvalidName, Reader, StreamSink, UploadSlot
from bungalow.identity import CurrentUser
from bungalow.log import logger

router = APIRouter(
    prefix="/api",
    dependencies=[Depends(modes.require_project_mode)],
)

# The upload's name, as encodeURIComponent(name): never in the URL, because
# the access log records path and query.
FILENAME_HEADER = "x-bungalow-filename"
RETRY_AFTER_S = 5

OnConflict = Literal["ask", "replace", "keep_both"]
# A listing's marks as of this stamp, not files_seen_at: the visit's own once
# its PUT has moved it. Malformed: 422.
Since = Annotated[
    str | None, AfterValidator(lambda raw: None if raw is None else filestore.iso_stamp(raw))
]


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _error(
    status: int, error: str, message: str, headers: dict[str, str] | None = None, **extra: Any
) -> HTTPException:
    return HTTPException(
        status_code=status, detail={"error": error, "message": message, **extra}, headers=headers
    )


def _size(n: int) -> str:
    """The client's formatSize, for messages."""
    for unit, scale in (("GB", 1024**3), ("MB", MIB), ("KB", 1024)):
        if n >= scale:
            return f"{n / scale:.1f}".removesuffix(".0") + f" {unit}"
    return f"{n} B"


def _invalid_name(reason: str) -> HTTPException:
    return _error(422, "invalid_name", filestore.NAME_MESSAGES[reason], reason=reason)


def _checked_name(raw: str) -> tuple[str, str]:
    """``(name, name_key)``, or 422 ``invalid_name`` with its reason —
    here rather than in a Pydantic validator, so the refusal keeps the
    store's error shape. A lone surrogate never gets this far
    (``security.refuse_surrogates``)."""
    try:
        name = filestore.clean_name(raw)
        return name, filestore.name_key(name)
    except InvalidName as exc:
        raise _invalid_name(exc.reason) from None


def _upload_name(request: Request) -> tuple[str, str]:
    raw = request.headers.get(FILENAME_HEADER, "")
    if not raw.isascii():
        raise _invalid_name("bad_character")
    try:
        decoded = urllib.parse.unquote(raw, errors="strict")
    except UnicodeDecodeError:
        raise _invalid_name("bad_character") from None
    return _checked_name(decoded)


def _too_many_entries(scope: str) -> HTTPException:
    if scope == "project":
        top = filestore.ENTRIES_PER_PROJECT_MAX
        message = f"A project holds at most {top:,} files and folders."
    else:
        top = filestore.ENTRIES_PER_PERSON_MAX
        message = f"You can have at most {top:,} files and folders across your projects."
    return _error(422, "too_many_entries", message, max=top, scope=scope)


def _too_many_versions(scope: str) -> HTTPException:
    if scope == "file":
        top = filestore.VERSIONS_PER_FILE_MAX
        message = f"A file keeps at most {top:,} versions. Delete old versions to add more."
    else:
        top = filestore.VERSIONS_PER_PERSON_MAX
        message = f"You can have at most {top:,} file versions across your projects."
    return _error(422, "too_many_versions", message, max=top, scope=scope)


def _quota_exceeded(used: int, quota: int, needed: int) -> HTTPException:
    left = max(0, quota - used)
    return _error(
        507,
        "quota_exceeded",
        f"This file may need {_size(needed)}, but only {_size(left)} of your"
        f" {_size(quota)} is left.",
        used_bytes=used,
        quota_bytes=quota,
        needed_bytes=needed,
    )


def _low_disk() -> HTTPException:
    return _error(507, "low_disk", filestore.LOW_DISK_MESSAGE)


def _length_mismatch() -> HTTPException:
    return _error(400, "length_mismatch", "The upload's size didn't match what it declared.")


async def _count(db: aiosqlite.Connection, sql: str, *params: Any) -> int:
    async with db.execute(sql, params) as cursor:
        return int((await cursor.fetchone())[0])


async def _entry_by_key(
    db: aiosqlite.Connection, project_id: str, folder_id: str | None, key: str
) -> aiosqlite.Row | None:
    async with db.execute(
        "SELECT * FROM project_entries"
        " WHERE project_id = ? AND COALESCE(parent_id, '') = ? AND name_key = ?",
        (project_id, folder_id or "", filestore.stored_key(project_id, key)),
    ) as cursor:
        return await cursor.fetchone()


_entry_scope = filestore.entry_scope
_version_scope = filestore.version_scope


def _refused(refused: filestore.StoreRefused) -> HTTPException:
    """A store refusal as the route's own error shape."""
    facts = refused.facts
    if refused.code == "quota":
        return _quota_exceeded(facts["used"], facts["quota"], facts["needed"])
    if refused.code == "too_many_entries":
        return _too_many_entries(facts["scope"])
    if refused.code == "too_many_versions":
        return _too_many_versions(facts["scope"])
    if refused.code == "too_deep":
        return _too_deep()
    if refused.code == "kind_conflict":
        return _error(409, "kind_conflict", "A file with that name is already here.")
    return HTTPException(status_code=404, detail="file not found")


async def _check_caps(
    db: aiosqlite.Connection, uid: str, project_id: str, replacing: aiosqlite.Row | None
) -> None:
    """The row caps before any byte is read; the finalize re-applies them."""
    entries, versions = await filestore.person_counts(db, uid)
    if replacing is None:
        in_project = await _count(
            db, "SELECT COUNT(*) FROM project_entries WHERE project_id = ?", project_id
        )
        if in_project >= filestore.ENTRIES_PER_PROJECT_MAX:
            raise _too_many_entries("project")
        if entries >= filestore.ENTRIES_PER_PERSON_MAX:
            raise _too_many_entries("person")
    elif await _version_scope(db, replacing["id"]) == "file":
        raise _too_many_versions("file")
    if versions >= filestore.VERSIONS_PER_PERSON_MAX:
        raise _too_many_versions("person")


@router.post("/projects/{project_id}/files", status_code=201)
async def upload_file(
    project_id: str,
    request: Request,
    response: Response,
    identity: CurrentUser,
    db: DbConnection,
    folder_id: str | None = None,
    on_conflict: OnConflict = "ask",
) -> dict[str, Any]:
    """Stream one file into a project folder (``folder_id`` absent = the
    root). A raw ``application/octet-stream`` body with ``X-Bungalow-Upload:
    1``, ``X-Bungalow-Filename: encodeURIComponent(name)`` and a
    ``Content-Length``; the handler declares no body parameter, so nothing
    reads the body before it does.

    Before a byte is read: the project and folder (404), the name (422
    ``invalid_name``), the length (411), the per-file cap (413), the
    conflict policy — ``ask`` onto an existing name is 409 ``name_conflict``
    and ``replace`` onto a folder 409 ``kind_conflict``, both with
    ``existing`` — the row caps (422), one upload per person and
    ``STORE_UPLOAD_CONCURRENCY`` app-wide (429 ``uploads_busy`` with
    ``Retry-After``), the quota and the disk floor (507). The body is then
    streamed to a ``.part`` (never held whole), checked every
    ``CHECKPOINT_BYTES`` against the disk, classified, and renamed to its
    blob path BEFORE the rows are written: a shielded finalize task
    re-applies everything under ``BEGIN IMMEDIATE`` and a cancelled request
    never interrupts it. 201 ``{outcome: created | replaced | kept_both,
    deduped, entry}``; 200 ``{outcome: "unchanged", entry}`` for a replace
    with the latest version's bytes."""
    state = request.app.state
    settings = state.settings
    uid = identity.uid
    await projects.owned_project(project_id, identity, db)
    if folder_id is not None:
        await projects.owned_entry(project_id, folder_id, identity, db, kind="folder")
    name, key = _upload_name(request)
    declared_header = request.headers.get("content-length", "")
    if not declared_header.isdigit():
        raise _error(411, "length_required", "The upload must declare its size.")
    declared = int(declared_header)
    caps = await limits.in_force(db, settings)
    max_bytes = caps["project_file_max_mb"] * MIB
    if declared > max_bytes:
        raise _error(
            413,
            "file_too_large",
            f"This file is over the {_size(max_bytes)} limit per file.",
            max_bytes=max_bytes,
        )
    existing = await _entry_by_key(db, project_id, folder_id, key)
    if existing is not None and on_conflict == "ask":
        raise _error(
            409,
            "name_conflict",
            "Something with that name is already here.",
            existing=await filestore.entry_out(db, existing),
        )
    if existing is not None and on_conflict == "replace" and existing["kind"] == "folder":
        raise _error(
            409,
            "kind_conflict",
            "A folder with that name is already here.",
            existing=await filestore.entry_out(db, existing),
        )
    replacing = existing if existing is not None and on_conflict == "replace" else None
    await _check_caps(db, uid, project_id, replacing)

    uploads: dict[str, UploadSlot] = state.store_uploads
    live: set[str] = state.store_live
    if uid in uploads or len(uploads) >= filestore.STORE_UPLOAD_CONCURRENCY:
        message = (
            "Another upload of yours is in progress."
            if uid in uploads
            else "Too many uploads are in progress."
        )
        raise _error(
            429,
            "uploads_busy",
            f"{message} Try again in a moment.",
            headers={"Retry-After": str(RETRY_AFTER_S)},
        )
    slot = UploadSlot(filestore.new_id(), declared, project_id=project_id)
    part = filestore.part_path(settings.data_dir, slot.upload_id)
    uploads[uid] = slot
    live.add(slot.upload_id)
    sink: StreamSink | None = None
    handed_over = False
    try:
        quota = caps["project_quota_mb"] * MIB
        used = await filestore.used_bytes(db, uid)
        if used + declared > quota:
            raise _quota_exceeded(used, quota, declared)
        min_free = caps["min_free_disk_mb"] * MIB
        if not filestore.disk_ok(settings.data_dir, uploads, min_free):
            raise _low_disk()
        sink = await asyncio.to_thread(StreamSink, part, project_id)
        await _stream(request, sink, slot, uploads, min_free)
        await asyncio.to_thread(sink.close)
        reader = await filestore.classify(part, sink, name, app=request.app, uid=uid)
        blob_id = filestore.new_id()
        live.add(blob_id)
        try:
            await asyncio.to_thread(filestore.place_blob, settings.data_dir, part, blob_id)
        except BaseException:
            live.discard(blob_id)
            raise
        # From here the finalize owns the slot, the live ids and the cleanup.
        handed_over = True
        task = keyring.spawn(
            _finalize(
                state,
                slot,
                uid=uid,
                project_id=project_id,
                folder_id=folder_id,
                name=name,
                key=key,
                on_conflict=on_conflict,
                blob_id=blob_id,
                sha256=sink.sha256,
                size=sink.size,
                reader=reader,
                quota=quota,
            ),
            [project_id],
        )
        state.finalizers.add(task)
        task.add_done_callback(functools.partial(_settled, state.finalizers))
    finally:
        if not handed_over:
            if sink is not None:
                _discard_later(sink)
            with contextlib.suppress(OSError):
                part.unlink()
            live.discard(slot.upload_id)
            if uploads.get(uid) is slot:
                del uploads[uid]
    status, body = await asyncio.shield(task)
    response.status_code = status
    return body


def _settled(finalizers: set[asyncio.Task[Any]], task: asyncio.Task[Any]) -> None:
    finalizers.discard(task)
    if task.cancelled():
        return
    # Retrieved here: a request that went away never reads the outcome.
    exc = task.exception()
    if exc is not None and not isinstance(exc, HTTPException):
        logger.warning("project upload finalize failed: %s", type(exc).__name__)


def _discard_later(sink: StreamSink) -> None:
    # Off the loop: a write still running in its thread holds the sink's lock.
    try:
        asyncio.get_running_loop().run_in_executor(None, sink.discard)
    except RuntimeError:
        sink.discard()


async def _stream(
    request: Request,
    sink: StreamSink,
    slot: UploadSlot,
    uploads: dict[str, UploadSlot],
    min_free: int,
) -> None:
    """The body into ``sink`` in coalesced writes, never more than one
    ``FLUSH_BYTES`` buffer in memory, with the disk re-checked at every
    checkpoint. Ends with exactly the declared length on disk or raises."""
    data_dir = request.app.state.settings.data_dir
    loop = asyncio.get_running_loop()
    buffer = bytearray()
    last_flush = loop.time()

    async def flush() -> None:
        nonlocal buffer, last_flush
        data, buffer = buffer, bytearray()
        await asyncio.to_thread(sink.write, data)
        slot.received = sink.size
        last_flush = loop.time()
        if sink.unsynced >= filestore.CHECKPOINT_BYTES:
            await asyncio.to_thread(sink.checkpoint)
            if not filestore.disk_ok(data_dir, uploads, min_free):
                raise _low_disk()

    body = gates.bounded_stream(
        request,
        slot.declared,
        filestore.UPLOAD_IDLE_TIMEOUT_S,
        floor_bps=filestore.UPLOAD_FLOOR_BPS,
    )
    try:
        async with contextlib.aclosing(body) as chunks:
            async for chunk in chunks:
                buffer += chunk
                if (
                    len(buffer) >= filestore.FLUSH_BYTES
                    or loop.time() - last_flush >= filestore.FLUSH_INTERVAL_S
                ):
                    await flush()
        if buffer:
            await flush()
    except gates.BodyOverLimit:
        raise _length_mismatch() from None
    except gates.BodyStalled:
        logger.info("project upload dropped: stalled")
        raise _error(
            408,
            "upload_stalled",
            "The upload was stopped: the connection is too slow or was lost.",
        ) from None
    except ClientDisconnect:
        logger.info("project upload aborted by the client")
        raise _error(400, "upload_aborted", "The upload was interrupted.") from None
    if sink.size != slot.declared:
        raise _length_mismatch()


class _NameTaken(Exception):
    """The entry insert hit ``idx_entries_name``: re-evaluate as a conflict."""


async def _finalize(state: State, slot: UploadSlot, **fields: Any) -> tuple[int, dict[str, Any]]:
    """The finalize task: its own connection (the request's closes with a
    cancelled request), the rows under ``BEGIN IMMEDIATE`` with an
    ``idx_entries_name`` race re-evaluated once, then — whatever the outcome
    — the renamed bytes unlinked when no ``file_blobs`` row names them
    (checked, never assumed: a dedup, a refusal or a rollback), and the
    slot and live ids released, even when the connection fails to open or
    to close."""
    data_dir: Path = state.settings.data_dir
    blob_id: str = fields["blob_id"]
    try:
        try:
            conn = await connect(db_path(data_dir))
        except BaseException:
            # No connection, so no row can name the new bytes.
            await asyncio.to_thread(filestore.unlink_blobs, data_dir, [blob_id])
            raise
        try:
            return await _rows_or_drop(conn, data_dir, fields)
        finally:
            await conn.close()
    finally:
        state.store_live.discard(slot.upload_id)
        state.store_live.discard(blob_id)
        if state.store_uploads.get(fields["uid"]) is slot:
            del state.store_uploads[fields["uid"]]


async def _rows_or_drop(
    conn: aiosqlite.Connection, data_dir: Path, fields: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    try:
        try:
            return await _finalize_rows(conn, data_dir, **fields)
        except _NameTaken:
            return await _finalize_rows(conn, data_dir, **fields)
    finally:
        await filestore.drop_if_rowless(conn, data_dir, fields["blob_id"])


async def _finalize_rows(
    conn: aiosqlite.Connection,
    data_dir: Path,
    *,
    uid: str,
    project_id: str,
    folder_id: str | None,
    name: str,
    key: str,
    on_conflict: OnConflict,
    blob_id: str,
    sha256: str,
    size: int,
    reader: Reader,
    quota: int,
) -> tuple[int, dict[str, Any]]:
    now = _now()
    await conn.execute("BEGIN IMMEDIATE")
    try:
        if not await _count(
            conn, "SELECT COUNT(*) FROM projects WHERE id = ? AND owner_uid = ?", project_id, uid
        ):
            raise HTTPException(status_code=404, detail="project not found")
        if folder_id is not None and not await _count(
            conn,
            "SELECT COUNT(*) FROM project_entries WHERE id = ? AND project_id = ?"
            " AND kind = 'folder'",
            folder_id,
            project_id,
        ):
            raise HTTPException(status_code=404, detail="folder not found")
        existing = await _entry_by_key(conn, project_id, folder_id, key)
        target: aiosqlite.Row | None = None
        entry_name, outcome = name, "created"
        if existing is not None:
            if on_conflict == "ask":
                raise _error(
                    409,
                    "name_conflict",
                    "Something with that name is already here.",
                    existing=await filestore.entry_out(conn, existing),
                )
            if on_conflict == "replace" and existing["kind"] == "folder":
                raise _error(
                    409,
                    "kind_conflict",
                    "A folder with that name is already here.",
                    existing=await filestore.entry_out(conn, existing),
                )
            if on_conflict == "replace":
                target, outcome = existing, "replaced"
            else:
                taken = await _folder_keys(conn, project_id, folder_id)
                try:
                    entry_name = filestore.keep_both_name(name, "file", taken)
                except InvalidName as exc:
                    raise _invalid_name(exc.reason) from None
                outcome = "kept_both"
        try:
            chosen, deduped = await filestore.choose_blob(
                conn,
                data_dir,
                uid=uid,
                blob_id=blob_id,
                sha256=sha256,
                size=size,
                quota=quota,
                now=now,
                project_id=project_id,
            )
        except filestore.StoreRefused as refused:
            raise _refused(refused) from None
        if target is not None:
            async with conn.execute(
                "SELECT blob_id FROM project_file_versions WHERE entry_id = ?"
                " ORDER BY number DESC LIMIT 1",
                (target["id"],),
            ) as cursor:
                latest = await cursor.fetchone()
            if latest is not None and latest["blob_id"] == chosen:
                await conn.rollback()
                logger.info(
                    "project upload uid=%s project=%s entry=%s size=%d outcome=unchanged",
                    uid,
                    project_id,
                    target["id"],
                    size,
                )
                unchanged = await filestore.entry_out(conn, target)
                return 200, {"outcome": "unchanged", "entry": unchanged}
            entry_id = target["id"]
            action = "replaced"
            await conn.execute(
                "UPDATE project_entries SET updated_at = ? WHERE id = ?", (now, entry_id)
            )
        else:
            action = "uploaded"
            try:
                entry_id = await filestore.insert_entry(
                    conn,
                    project_id=project_id,
                    uid=uid,
                    parent_id=folder_id,
                    name=entry_name,
                    key=filestore.name_key(entry_name),
                    kind="file",
                    now=now,
                )
            except filestore.StoreRefused as refused:
                if refused.code == "name_taken":
                    raise _NameTaken from None
                raise _refused(refused) from None
        try:
            version_id, _ = await filestore.insert_version(
                conn,
                project_id=project_id,
                uid=uid,
                entry_id=entry_id,
                blob_id=chosen,
                size=size,
                action=action,
                reader=reader,
                now=now,
            )
        except filestore.StoreRefused as refused:
            raise _refused(refused) from None
        await conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    logger.info(
        "project upload uid=%s project=%s entry=%s version=%s size=%d reader=%s outcome=%s"
        " deduped=%s",
        uid,
        project_id,
        entry_id,
        version_id,
        size,
        reader.reader,
        outcome,
        deduped,
    )
    async with conn.execute("SELECT * FROM project_entries WHERE id = ?", (entry_id,)) as cursor:
        row = await cursor.fetchone()
    entry = await filestore.entry_out(conn, row)
    return 201, {"outcome": outcome, "deduped": deduped, "entry": entry}


@router.get("/storage")
async def storage(request: Request, identity: CurrentUser, db: DbConnection) -> dict[str, Any]:
    """The person's own figures for the Files UI: bytes used against the
    quota, the per-file cap, whether uploads are paused for low disk (never
    the disk's own figures), and the row caps."""
    state = request.app.state
    caps = await limits.in_force(db, state.settings)
    entries, _ = await filestore.person_counts(db, identity.uid)
    return {
        "used_bytes": await filestore.used_bytes(db, identity.uid),
        "quota_bytes": caps["project_quota_mb"] * MIB,
        "file_max_bytes": caps["project_file_max_mb"] * MIB,
        "low_disk": not filestore.disk_ok(
            state.settings.data_dir, state.store_uploads, caps["min_free_disk_mb"] * MIB
        ),
        "person_entries": entries,
        "person_entries_max": filestore.ENTRIES_PER_PERSON_MAX,
        "project_entries_max": filestore.ENTRIES_PER_PROJECT_MAX,
        "depth_max": filestore.DEPTH_MAX,
        "batch_max": filestore.BATCH_MAX,
    }


# --- folders, entries and the dry-run check ------------------------------------


def _too_deep(**extra: Any) -> HTTPException:
    top = filestore.DEPTH_MAX
    return _error(422, "too_deep", f"Folders can be nested at most {top} deep.", max=top, **extra)


async def _conflict(
    db: aiosqlite.Connection, error: str, message: str, row: aiosqlite.Row
) -> HTTPException:
    return _error(409, error, message, existing=await filestore.entry_out(db, row))


async def _folder_keys(
    db: aiosqlite.Connection, project_id: str, folder_id: str | None
) -> set[str]:
    async with db.execute(
        "SELECT name, name_key FROM project_entries"
        " WHERE project_id = ? AND COALESCE(parent_id, '') = ?",
        (project_id, folder_id or ""),
    ) as cursor:
        return {filestore.row_key(project_id, row) for row in await cursor.fetchall()}


class FolderIn(BaseModel):
    parent_id: str | None = None
    name: str
    on_conflict: Literal["ask", "keep_both", "merge"] = "ask"


@router.post("/projects/{project_id}/folders", status_code=201)
async def create_folder(
    project_id: str, body: FolderIn, response: Response, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """``{parent_id (null = the root), name, on_conflict}`` → 201
    FolderEntry. A name already taken in that folder: ``ask`` is 409
    ``name_conflict``; ``keep_both`` picks a free name (``docs (2)``);
    ``merge`` answers the folder already there with 200 — how a dropped
    tree's folders are made, parents first — and is 409 ``kind_conflict``
    when a file has the name. 422 ``invalid_name``, ``too_deep`` (past
    ``DEPTH_MAX`` levels) or ``too_many_entries``."""
    uid = identity.uid
    await projects.owned_project(project_id, identity, db)
    name, key = _checked_name(body.name)
    folder_id = filestore.new_id()
    now = _now()
    await db.execute("BEGIN IMMEDIATE")
    try:
        depth = 0
        if body.parent_id is not None:
            await projects.owned_entry(project_id, body.parent_id, identity, db, kind="folder")
            depth = len(await filestore.folder_path(db, project_id, body.parent_id))
        if depth >= filestore.DEPTH_MAX:
            raise _too_deep()
        existing = await _entry_by_key(db, project_id, body.parent_id, key)
        if existing is not None:
            if body.on_conflict == "merge" and existing["kind"] == "folder":
                await db.rollback()
                response.status_code = 200
                return await filestore.entry_out(db, existing)
            if body.on_conflict == "merge":
                raise await _conflict(
                    db, "kind_conflict", "A file with that name is already here.", existing
                )
            if body.on_conflict == "ask":
                raise await _conflict(
                    db, "name_conflict", "Something with that name is already here.", existing
                )
            try:
                taken = await _folder_keys(db, project_id, body.parent_id)
                name = filestore.keep_both_name(name, "folder", taken)
            except InvalidName as exc:
                raise _invalid_name(exc.reason) from None
            key = filestore.name_key(name)
        cursor = await db.execute(
            "INSERT INTO project_entries (id, project_id, owner_uid, parent_id, kind, name,"
            " name_key, created_at, updated_at) SELECT ?, ?, ?, ?, 'folder', ?, ?, ?, ?"
            " WHERE (SELECT COUNT(*) FROM project_entries WHERE project_id = ?) < ?"
            " AND (SELECT COUNT(*) FROM project_entries WHERE owner_uid = ?) < ?",
            (
                folder_id,
                project_id,
                uid,
                body.parent_id,
                codec.seal(project_id, name),
                filestore.stored_key(project_id, key),
                now,
                now,
                project_id,
                filestore.ENTRIES_PER_PROJECT_MAX,
                uid,
                filestore.ENTRIES_PER_PERSON_MAX,
            ),
        )
        if cursor.rowcount == 0:
            raise _too_many_entries(await _entry_scope(db, project_id))
        await db.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    logger.info("project folder created uid=%s project=%s folder=%s", uid, project_id, folder_id)
    row = await projects.owned_entry(project_id, folder_id, identity, db)
    return await filestore.entry_out(db, row)


@router.get("/projects/{project_id}/folders")
async def list_folders(
    project_id: str, identity: CurrentUser, db: DbConnection, since: Since = None
) -> dict[str, Any]:
    """Every folder of the project, files never: ``{folders: [{id, name,
    parent_id, changed_unseen}]}`` (``parent_id`` null at the root), by name
    key — so siblings come in the listing's order and the client builds the
    tree from ``parent_id``. At most the project's entry cap of rows."""
    await projects.owned_project(project_id, identity, db)
    async with db.execute(
        "SELECT id, name, parent_id FROM project_entries WHERE project_id = ? AND kind = 'folder'",
        (project_id,),
    ) as cursor:
        rows = sorted(await cursor.fetchall(), key=lambda r: (filestore.name_key(r[1]), r[0]))
    marked = await filestore.changed_unseen(db, project_id, identity.uid, since) if rows else set()
    return {
        "folders": [
            {"id": r[0], "name": r[1], "parent_id": r[2], "changed_unseen": r[0] in marked}
            for r in rows
        ]
    }


@router.get("/projects/{project_id}/folders/{folder}")
async def list_folder(
    project_id: str, folder: str, identity: CurrentUser, db: DbConnection, since: Since = None
) -> dict[str, Any]:
    """``folder`` is a folder id or ``root``: ``{folder: {id, name, path},
    project_entries, entries, seen_upto}`` — ``path`` the folder's ancestors
    from the root down (the root itself excluded), ``project_entries`` the
    project's count against its cap, ``entries`` the folder's folders first,
    then its files, each by name key, and ``seen_upto`` what the files-seen
    PUT may record for it (``filestore.seen_upto``, read before the marks)."""
    await projects.owned_project(project_id, identity, db)
    upto = await filestore.seen_upto(db, project_id, identity.uid)
    folder_id: str | None = None
    name: str | None = None
    path: list[dict[str, str]] = []
    if folder != "root":
        row = await projects.owned_entry(project_id, folder, identity, db, kind="folder")
        folder_id, name = row["id"], row["name"]
        path = (await filestore.folder_path(db, project_id, folder_id))[:-1]
    async with db.execute(
        "SELECT * FROM project_entries WHERE project_id = ? AND COALESCE(parent_id, '') = ?",
        (project_id, folder_id or ""),
    ) as cursor:
        rows = sorted(
            await cursor.fetchall(),
            key=lambda r: (r["kind"] == "file", filestore.name_key(r["name"]), r["id"]),
        )
    total = await _count(
        db, "SELECT COUNT(*) FROM project_entries WHERE project_id = ?", project_id
    )
    return {
        "folder": {"id": folder_id, "name": name, "path": path},
        "project_entries": total,
        "entries": await filestore.entries_out(db, rows, since),
        "seen_upto": upto,
    }


class CheckFile(BaseModel):
    dir: str
    name: str


class CheckIn(BaseModel):
    folder_id: str | None = None
    dirs: list[str] = Field(default_factory=list)
    files: list[CheckFile] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Step:
    """Where a walked path ends: an existing folder (``place`` its id, None
    for the root), a folder still to make (``place`` its anchor and keys),
    or why it can't be made."""

    state: str
    place: Any = None
    existing: aiosqlite.Row | None = None
    reason: str | None = None


class _TreePlan:
    """``files/check``'s resolution: every raw path segment through the
    name rules, against the project's entries as they stand, creating
    nothing — so a raw NFD or trailing-space name finds the entry it maps
    to. Depth counts from the drop target."""

    def __init__(self, target: str | None, depth: int, rows: Sequence[aiosqlite.Row]) -> None:
        self.target = target
        self.depth = depth
        self.children = {(row["parent_id"], row["name_key"]): row for row in rows}
        self.new_dirs: set[tuple[Any, ...]] = set()
        self.new_files: set[tuple[Any, ...]] = set()

    def _walk(self, raw: str) -> _Step:
        at: str | None = self.target
        new: tuple[Any, ...] | None = None
        step = _Step("exists", place=at)
        for index, segment in enumerate(raw.split("/") if raw else []):
            if step.state in ("conflict", "invalid"):
                return _Step("blocked")
            try:
                key = filestore.name_key(filestore.clean_name(segment))
            except InvalidName as exc:
                step = _Step("invalid", reason=exc.reason)
                continue
            if self.depth + index + 1 > filestore.DEPTH_MAX:
                step = _Step("invalid", reason="too_deep")
                continue
            if new is not None:
                new = (*new, key)
                step = _Step("new", place=new)
                continue
            row = self.children.get((at, key))
            if row is None:
                new = (at, key)
                step = _Step("new", place=new)
            elif row["kind"] == "folder":
                at = row["id"]
                step = _Step("exists", place=at, existing=row)
            else:
                step = _Step("conflict", existing=row)
        return step

    def dir(self, raw: str) -> _Step:
        if not raw:
            return _Step("invalid", reason="empty")
        step = self._walk(raw)
        if step.state == "new":
            self.new_dirs.add(step.place)
        return step

    def file(self, raw_dir: str, raw_name: str) -> _Step:
        where = self._walk(raw_dir)
        if where.state not in ("exists", "new"):
            return _Step("blocked")
        try:
            key = filestore.name_key(filestore.clean_name(raw_name))
        except InvalidName as exc:
            return _Step("invalid", reason=exc.reason)
        if where.state == "exists":
            row = self.children.get((where.place, key))
            if row is not None:
                return _Step("conflict", existing=row)
        self.new_files.add((where.place, key))
        return _Step("new")


@router.post("/projects/{project_id}/files/check")
async def check_names(
    project_id: str, body: CheckIn, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """A dry run for a drop or a picker selection into ``folder_id`` (null
    = the root), creating nothing: ``dirs`` are relative folder paths and
    each file names its ``dir`` ("" = the target), separated by ``/``, at
    most ``BATCH_MAX`` in all (422 ``too_many_items``). Answers by index,
    ``{dirs: [DirPlan], files: [FilePlan], new_entries, project_entries}``.
    A dir is ``new``, ``exists`` (a folder has the name: the drop merges
    into it), ``conflict`` (a file has it), ``invalid`` (with the name
    reason or ``too_deep``) or ``blocked`` (under one that is conflict,
    invalid or blocked); a file is ``new``, ``conflict`` (any entry has its
    name), ``invalid`` or ``blocked``. ``existing`` rides a conflict and an
    exists. ``new_entries`` counts what the request would really add."""
    await projects.owned_project(project_id, identity, db)
    if len(body.dirs) + len(body.files) > filestore.BATCH_MAX:
        raise _error(
            422,
            "too_many_items",
            f"At most {filestore.BATCH_MAX} names can be checked at once.",
            max=filestore.BATCH_MAX,
        )
    depth = 0
    if body.folder_id is not None:
        await projects.owned_entry(project_id, body.folder_id, identity, db, kind="folder")
        depth = len(await filestore.folder_path(db, project_id, body.folder_id))
    async with db.execute(
        "SELECT * FROM project_entries WHERE project_id = ?", (project_id,)
    ) as cursor:
        rows = filestore.plain_rows(project_id, await cursor.fetchall())
    plan = _TreePlan(body.folder_id, depth, rows)
    dirs = [plan.dir(path) for path in body.dirs]
    files = [plan.file(item.dir, item.name) for item in body.files]
    cited = {
        step.existing["id"]: step.existing for step in dirs + files if step.existing is not None
    }
    shapes = {entry["id"]: entry for entry in await filestore.entries_out(db, list(cited.values()))}

    def out(step: _Step) -> dict[str, Any]:
        plan_out: dict[str, Any] = {"state": step.state}
        if step.existing is not None:
            plan_out["existing"] = shapes[step.existing["id"]]
        if step.reason is not None:
            plan_out["reason"] = step.reason
        return plan_out

    return {
        "dirs": [out(step) for step in dirs],
        "files": [out(step) for step in files],
        "new_entries": len(plan.new_dirs) + len(plan.new_files),
        "project_entries": len(rows),
    }


# --- moving and deleting several ---------------------------------------------------
# Registered before the {entry_id} routes; "move", "delete" and "delete-summary"
# could never be taken for an id anyway (``filestore.is_id``: 32 hex only).

# A move never replaces: a clash is kept both, skipped, or — a folder meeting
# a folder — merged.
_MOVE_CHOICES = {
    "file": frozenset({"keep_both", "skip"}),
    "folder": frozenset({"keep_both", "skip"}),
    "dir": frozenset({"keep_both", "skip"}),
    "merge": frozenset({"merge", "keep_both", "skip"}),
}
_MOVE_COUNTS = ("moved", "merged", "unchanged", "gone", "kept_both", "skipped")


def _clash_kind(moved: str, there: str) -> str:
    """The upload's names — a file meeting a file, a file meeting a folder,
    a folder meeting a file — plus ``merge``."""
    if moved == "file":
        return "file" if there == "file" else "folder"
    return "dir" if there == "file" else "merge"


def _too_many_items(top: int, what: str) -> HTTPException:
    return _error(422, "too_many_items", f"At most {top:,} {what} at once.", max=top)


@dataclass(frozen=True, slots=True)
class _Clash:
    source: Any
    existing: Any
    kind: str
    dest: str | None
    level: int


class _MovePlan:
    """The move's resolution, pure over the project's rows as loaded inside
    the transaction. Ids that are no entry here are ``gone``, ids inside
    another moved folder go with it uncounted, items already in ``to`` are
    ``unchanged``; then the refusals (422, the whole request), then each
    item placed: a free name lands, a clash is settled by its own decision,
    else the standing choice for its kind, else left unresolved. A merge
    plans the folder's children into the one there under the same rules, so
    a clash inside surfaces only once Merge is chosen; it counts as
    ``merged`` only if it changed something — a row of it landed, or a
    folder of it was emptied and deleted.

    The invariant the writes rely on: every landing ``(parent, name_key)``
    is free against that folder's rows as they stand here — a row moving
    away frees nothing — and against every other landing, so the rows can
    be updated one at a time (SQLite checks UNIQUE row by row anyway)."""

    def __init__(
        self,
        rows: Sequence[Any],
        to: str | None,
        ids: Sequence[str],
        on_conflict: Mapping[str, str],
        decisions: Mapping[str, str],
    ) -> None:
        self.rows = {row["id"]: row for row in rows}
        self.kids: dict[str | None, list[Any]] = defaultdict(list)
        self.named: dict[tuple[str | None, str], Any] = {}
        for row in sorted(rows, key=lambda r: (r["kind"] == "file", r["name_key"], r["id"])):
            self.kids[row["parent_id"]].append(row)
            self.named[(row["parent_id"], row["name_key"])] = row
        self.on_conflict = on_conflict
        self.decisions = decisions
        self.counts = dict.fromkeys(_MOVE_COUNTS, 0)
        # (parent_id, name, name_key, id) per moved row, in plan order.
        self.updates: list[tuple[str | None, str, str, str]] = []
        self.merged_away: list[str] = []
        self.unresolved: list[_Clash] = []
        self._landed: dict[str | None, set[str]] = defaultdict(set)
        self._kept: set[str | None] = set()
        self._heights: dict[str, int] = {}
        # Per top-level merge: did its subtree land a row, and its merged-away folders.
        self._merges: list[tuple[bool, list[str]]] = []
        self._place(self._movers(to, ids), to, 0)
        self.emptied = self._emptied()
        deleted = set(self.emptied)
        self.counts["merged"] = sum(
            landed or not deleted.isdisjoint(folders) for landed, folders in self._merges
        )

    def ancestry(self, folder_id: str | None) -> list[str]:
        """``folder_id`` and its ancestors, nearest first: its depth."""
        chain: list[str] = []
        while folder_id is not None and len(chain) <= filestore.DEPTH_MAX:
            chain.append(folder_id)
            folder_id = self.rows[folder_id]["parent_id"]
        return chain

    def path(self, folder_id: str | None) -> list[dict[str, str]]:
        return [
            {"id": folder, "name": self.rows[folder]["name"]}
            for folder in reversed(self.ancestry(folder_id))
        ]

    def conflicts(self) -> list[_Clash]:
        """Top level first, then by destination path, folders before files."""

        def order(clash: _Clash) -> tuple[Any, ...]:
            where = [self.rows[f]["name_key"] for f in reversed(self.ancestry(clash.dest))]
            source = clash.source
            return (clash.level, where, source["kind"] == "file", source["name_key"], source["id"])

        return sorted(self.unresolved, key=order)

    def _height(self, folder_id: str) -> int:
        if folder_id not in self._heights:
            below = [
                self._height(kid["id"]) for kid in self.kids[folder_id] if kid["kind"] == "folder"
            ]
            self._heights[folder_id] = 1 + max(below, default=0)
        return self._heights[folder_id]

    def _movers(self, to: str | None, ids: Sequence[str]) -> list[Any]:
        unique = list(dict.fromkeys(ids))
        chosen = {entry_id: self.rows[entry_id] for entry_id in unique if entry_id in self.rows}
        self.counts["gone"] = len(unique) - len(chosen)
        if any(folder in chosen for folder in self.ancestry(to)):
            raise _error(
                422, "into_itself", "A folder can't be moved into itself or a folder inside it."
            )
        movers = []
        for row in chosen.values():
            if any(folder in chosen for folder in self.ancestry(row["parent_id"])):
                continue
            if row["parent_id"] == to:
                self.counts["unchanged"] += 1
            else:
                movers.append(row)
        if len({row["name_key"] for row in movers}) < len(movers):
            raise _error(
                422,
                "duplicate_names",
                "Two of these items have the same name, so they can't go into one folder.",
            )
        depth = len(self.ancestry(to))
        for row in movers:
            if row["kind"] == "folder" and depth + self._height(row["id"]) > filestore.DEPTH_MAX:
                raise _too_deep(id=row["id"])
        return movers

    def _choice(self, source_id: str, kind: str) -> str | None:
        """Its own decision if that fits the clash, else the standing choice."""
        fits = _MOVE_CHOICES[kind]
        for choice in (self.decisions.get(source_id), self.on_conflict.get(kind)):
            if choice in fits:
                return choice
        return None

    def _land(self, item: Any, dest: str | None, name: str, key: str, level: int) -> None:
        self._landed[dest].add(key)
        self.updates.append((dest, name, key, item["id"]))
        if level == 0:
            self.counts["moved"] += 1

    def _place(self, items: Sequence[Any], dest: str | None, level: int) -> None:
        landed = self._landed[dest]
        kept_both: list[Any] = []
        merges: list[tuple[Any, Any]] = []
        for item in items:
            if item["parent_id"] == dest:
                continue
            key = item["name_key"]
            there = self.named.get((dest, key))
            if there is None:
                if key in landed:  # never: siblings and top-level movers have distinct keys
                    raise _error(422, "duplicate_names", "Two of these items have the same name.")
                self._land(item, dest, item["name"], key, level)
                continue
            kind = _clash_kind(item["kind"], there["kind"])
            choice = self._choice(item["id"], kind)
            if choice is None:
                self.unresolved.append(_Clash(item, there, kind, dest, level))
            elif choice == "skip":
                self.counts["skipped"] += 1
                self._kept.add(item["parent_id"])
            elif choice == "keep_both":
                kept_both.append(item)
            else:
                merges.append((item, there))
        # After every plain landing, so a kept name never takes one's place.
        taken = {row["name_key"] for row in self.kids[dest]} | landed
        for item in kept_both:
            try:
                name = filestore.keep_both_name(item["name"], item["kind"], taken)
            except InvalidName as exc:
                raise _invalid_name(exc.reason) from None
            key = filestore.name_key(name)
            taken.add(key)
            self._land(item, dest, name, key, level)
            self.counts["kept_both"] += 1
        for item, there in merges:
            rows, folders = len(self.updates), len(self.merged_away)
            self.merged_away.append(item["id"])
            self._place(self.kids[item["id"]], there["id"], level + 1)
            if level == 0:
                self._merges.append((len(self.updates) > rows, self.merged_away[folders:]))

    def _emptied(self) -> list[str]:
        """Merged-away folders nothing stays in, deepest first. One still
        holding a skipped item, or given something, stays — and so does the
        merged-away folder it is in."""
        emptied = []
        for folder_id in sorted(self.merged_away, key=lambda f: -len(self.ancestry(f))):
            if folder_id in self._kept or self._landed[folder_id]:
                self._kept.add(self.rows[folder_id]["parent_id"])
            else:
                emptied.append(folder_id)
        return emptied


class StandingChoices(BaseModel):
    file: Literal["keep_both", "skip"] | None = None
    folder: Literal["keep_both", "skip"] | None = None
    dir: Literal["keep_both", "skip"] | None = None
    merge: Literal["merge", "keep_both", "skip"] | None = None


class MoveIn(BaseModel):
    ids: list[str]
    to: str | None
    on_conflict: StandingChoices | None = None
    decisions: dict[str, Literal["merge", "keep_both", "skip"]] = Field(default_factory=dict)


async def _move_once(
    db: aiosqlite.Connection,
    project_id: str,
    identity: CurrentUser,
    body: MoveIn,
    standing: Mapping[str, str],
) -> tuple[_MovePlan, list[str]]:
    """One planned attempt under ``BEGIN IMMEDIATE``: rolled back when a
    clash is unresolved, else written and committed. ``(plan, blob ids to
    unlink)``; ``_NameTaken`` when the name index refused a write."""
    await db.execute("BEGIN IMMEDIATE")
    try:
        if body.to is not None:
            await projects.owned_entry(project_id, body.to, identity, db, kind="folder")
        async with db.execute(
            "SELECT * FROM project_entries WHERE project_id = ?", (project_id,)
        ) as cursor:
            rows = filestore.plain_rows(project_id, await cursor.fetchall())
        plan = _MovePlan(rows, body.to, body.ids, standing, body.decisions)
        if plan.unresolved:
            await db.rollback()
            return plan, []
        now = _now()
        await db.executemany(
            "UPDATE project_entries SET parent_id = ?, name = ?, name_key = ?, updated_at = ?"
            " WHERE id = ?",
            [
                (
                    parent,
                    codec.seal(project_id, name),
                    filestore.stored_key(project_id, key),
                    now,
                    entry_id,
                )
                for parent, name, key, entry_id in plan.updates
            ],
        )
        removed = 0
        if plan.emptied:
            # Re-checked here: a folder is never deleted with anything in it.
            cursor = await db.executemany(
                "DELETE FROM project_entries WHERE id = ? AND NOT EXISTS"
                " (SELECT 1 FROM project_entries c WHERE c.project_id = ? AND c.parent_id = ?)",
                [(folder_id, project_id, folder_id) for folder_id in plan.emptied],
            )
            removed = cursor.rowcount
        blob_ids = await filestore.release_versions(db, identity.uid) if removed else []
        if plan.updates or removed:
            await db.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
        await db.commit()
    except sqlite3.IntegrityError as exc:
        await db.rollback()
        if filestore.name_clash(exc):
            raise _NameTaken from exc
        raise
    except BaseException:
        await db.rollback()
        raise
    return plan, blob_ids


@router.post("/projects/{project_id}/entries/move")
async def move_entries(
    project_id: str, body: MoveIn, request: Request, identity: CurrentUser, db: DbConnection
) -> dict[str, int]:
    """``{ids, to (a folder id, null = the root), on_conflict?, decisions?}``
    → 200 ``{moved, merged, unchanged, gone, kept_both, skipped}``: the
    first four count the request's items (``moved`` includes those kept
    both; a merge that changed nothing is in none), the last two every
    clash settled that way, however deep.
    Stateless: each send is planned afresh (``_MovePlan``) against the
    database as it stands, all or nothing. An unresolved clash is 409
    ``move_conflicts {conflicts, counts}`` — the first ``BATCH_MAX``, built
    after the rollback — and nothing moves. 404 ``folder not found`` for
    ``to``; 422 ``too_many_items``, ``into_itself``, ``too_deep {id}``,
    ``duplicate_names``, ``invalid_name {reason: no_free_name}``. Never
    refused for the entry caps, the quota or the disk floor: no bytes are
    written, no entry is added."""
    uid = identity.uid
    await projects.owned_project(project_id, identity, db)
    if len(body.ids) > filestore.ENTRIES_PER_PROJECT_MAX:
        raise _too_many_items(filestore.ENTRIES_PER_PROJECT_MAX, "items can be moved")
    if len(body.decisions) > filestore.BATCH_MAX:
        raise _too_many_items(filestore.BATCH_MAX, "answers can be sent")
    standing = body.on_conflict.model_dump(exclude_none=True) if body.on_conflict else {}
    try:
        plan, blob_ids = await _move_once(db, project_id, identity, body, standing)
    except _NameTaken:
        plan, blob_ids = await _move_once(db, project_id, identity, body, standing)
    if plan.unresolved:
        clashes = plan.conflicts()
        shown = clashes[: filestore.BATCH_MAX]
        cited = {c.source["id"]: c.source for c in shown} | {
            c.existing["id"]: c.existing for c in shown
        }
        shapes = {e["id"]: e for e in await filestore.entries_out(db, list(cited.values()))}
        counts = dict.fromkeys(_MOVE_CHOICES, 0)
        for clash in clashes:
            counts[clash.kind] += 1
        logger.info(
            "project move asked uid=%s project=%s clashes=%d", uid, project_id, len(clashes)
        )
        raise _error(
            409,
            "move_conflicts",
            "Some of these names are already taken there. Nothing has been moved yet.",
            conflicts=[
                {
                    "id": clash.source["id"],
                    "clash": clash.kind,
                    "source": shapes[clash.source["id"]],
                    "existing": shapes[clash.existing["id"]],
                    "path": plan.path(clash.dest),
                }
                for clash in shown
            ],
            counts=counts,
        )
    logger.info(
        "project entries moved uid=%s project=%s to=%s %s rows=%d emptied=%d",
        uid,
        project_id,
        body.to,
        " ".join(f"{name}={value}" for name, value in plan.counts.items()),
        len(plan.updates),
        len(plan.emptied),
    )
    if blob_ids:
        await asyncio.to_thread(
            filestore.unlink_blobs, request.app.state.settings.data_dir, blob_ids
        )
    return plan.counts


class EntryIds(BaseModel):
    ids: list[str]


async def _parents(db: aiosqlite.Connection, project_id: str) -> dict[str, str | None]:
    async with db.execute(
        "SELECT id, parent_id FROM project_entries WHERE project_id = ?", (project_id,)
    ) as cursor:
        return {row[0]: row[1] for row in await cursor.fetchall()}


def _outermost(parents: Mapping[str, str | None], ids: Sequence[str]) -> tuple[list[str], int]:
    """``(the ids that are entries here and inside no other of them, how many
    are no entry here)``."""
    wanted = {entry_id: None for entry_id in ids if entry_id in parents}

    def nested(entry_id: str) -> bool:
        at = parents[entry_id]
        for _ in range(filestore.DEPTH_MAX + 1):
            if at is None or at in wanted:
                return at is not None
            at = parents.get(at)
        return False

    return [e for e in wanted if not nested(e)], len(set(ids)) - len(wanted)


@router.post("/projects/{project_id}/entries/delete-summary")
async def entries_delete_summary(
    project_id: str, body: EntryIds, identity: CurrentUser, db: DbConnection
) -> dict[str, int]:
    """``{ids}`` → ``{files, folders, versions, bytes_freed, chats_keeping,
    gone}`` over the union of their subtrees — overlaps once, a blob shared
    by two of them once, freed only when no version outside uses it —
    ``gone`` the ids that are no entry here."""
    await projects.owned_project(project_id, identity, db)
    if len(body.ids) > filestore.ENTRIES_PER_PROJECT_MAX:
        raise _too_many_items(filestore.ENTRIES_PER_PROJECT_MAX, "items can be deleted")
    outer, gone = _outermost(await _parents(db, project_id), body.ids)
    summary = await filestore.subtree_summary(db, project_id, outer, identity.uid)
    return {**summary, "gone": gone}


@router.post("/projects/{project_id}/entries/delete")
async def delete_entries(
    project_id: str, body: EntryIds, request: Request, identity: CurrentUser, db: DbConnection
) -> dict[str, int]:
    """``{ids}`` → 200 ``{deleted, gone}``: ``delete_entry``'s transaction
    for many — one ``BEGIN IMMEDIATE``, the unsent attachment rows,
    ``release_versions``, one activity bump when anything went, commit,
    then the unlink. An id inside another of them goes with it and counts
    once, as the outer."""
    uid = identity.uid
    await projects.owned_project(project_id, identity, db)
    if len(body.ids) > filestore.ENTRIES_PER_PROJECT_MAX:
        raise _too_many_items(filestore.ENTRIES_PER_PROJECT_MAX, "items can be deleted")
    await db.execute("BEGIN IMMEDIATE")
    try:
        outer, gone = _outermost(await _parents(db, project_id), body.ids)
        deleted = await filestore.delete_entries(
            db, project_id=project_id, uid=uid, entry_ids=outer, now=_now()
        )
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    logger.info(
        "project entries deleted uid=%s project=%s deleted=%d gone=%d entries=%d blobs=%d",
        uid,
        project_id,
        len(outer),
        gone,
        deleted.entries,
        len(deleted.blobs),
    )
    if deleted.blobs:
        await asyncio.to_thread(
            filestore.unlink_blobs, request.app.state.settings.data_dir, list(deleted.blobs)
        )
    return {"deleted": len(outer), "gone": gone}


RECENT_FILES_MAX = 20


@router.get("/projects/{project_id}/files/recent")
async def recent_files(
    project_id: str,
    identity: CurrentUser,
    db: DbConnection,
    limit: Annotated[int, Query(ge=1, le=RECENT_FILES_MAX)] = 6,
) -> dict[str, Any]:
    """``{files: [FileEntry + {path}]}`` — the files whose content changed
    most recently (their newest visible version), newest first; ``path``
    the parent folders, ``/``-joined, "" at the root. A rename or move
    makes no version, so it doesn't reorder."""
    await projects.owned_project(project_id, identity, db)
    async with db.execute(
        "SELECT e.*, MAX(v.created_at) AS changed_at FROM project_entries e"
        " JOIN project_file_versions v ON v.entry_id = e.id AND v.hidden_at IS NULL"
        " WHERE e.project_id = ? AND e.kind = 'file'"
        " GROUP BY e.id ORDER BY changed_at DESC, e.id LIMIT ?",
        (project_id, limit),
    ) as cursor:
        rows = await cursor.fetchall()
    entries = await filestore.entries_out(db, rows)
    for row, entry in zip(rows, entries, strict=True):
        folders = await filestore.folder_path(db, project_id, row["parent_id"])
        entry["path"] = "/".join(folder["name"] for folder in folders)
    return {"files": entries}


@router.get("/projects/{project_id}/files/{file_id}")
async def get_file(
    project_id: str, file_id: str, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """``{entry: FileEntry, path}`` — ``path`` the folders from the root
    down to the file's own (root excluded). For the viewer and deep links."""
    await projects.owned_project(project_id, identity, db)
    row = await projects.owned_entry(project_id, file_id, identity, db, kind="file")
    return {
        "entry": await filestore.entry_out(db, row),
        "path": await filestore.folder_path(db, project_id, row["parent_id"]),
    }


class EntryName(BaseModel):
    name: str


@router.put("/projects/{project_id}/entries/{entry_id}")
async def rename_entry(
    project_id: str, entry_id: str, body: EntryName, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """``{name}`` → the Entry renamed in place (no move). 409
    ``name_conflict`` when another entry in its folder has the name; a
    change of case alone (the same name key) is allowed. 422
    ``invalid_name``."""
    await projects.owned_project(project_id, identity, db)
    name, key = _checked_name(body.name)
    now = _now()
    await db.execute("BEGIN IMMEDIATE")
    try:
        row = await projects.owned_entry(project_id, entry_id, identity, db)
        clash = await _entry_by_key(db, project_id, row["parent_id"], key)
        if clash is not None and clash["id"] != row["id"]:
            raise await _conflict(
                db, "name_conflict", "Something with that name is already here.", clash
            )
        if name != row["name"]:
            await db.execute(
                "UPDATE project_entries SET name = ?, name_key = ?, updated_at = ? WHERE id = ?",
                (
                    codec.seal(project_id, name),
                    filestore.stored_key(project_id, key),
                    now,
                    entry_id,
                ),
            )
            await db.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    row = await projects.owned_entry(project_id, entry_id, identity, db)
    return await filestore.entry_out(db, row)


@router.get("/projects/{project_id}/entries/{entry_id}/delete-summary")
async def entry_delete_summary(
    project_id: str, entry_id: str, identity: CurrentUser, db: DbConnection
) -> dict[str, int]:
    """What deleting the entry removes, for its confirm: ``{files, folders,
    versions, bytes_freed, chats_keeping}`` — ``bytes_freed`` the distinct
    stored bytes nothing else uses, ``chats_keeping`` the chats whose
    attachments keep a version of it (its space comes back when they go)."""
    await projects.owned_project(project_id, identity, db)
    await projects.owned_entry(project_id, entry_id, identity, db)
    return await filestore.subtree_summary(db, project_id, [entry_id], identity.uid)


@router.delete("/projects/{project_id}/entries/{entry_id}", status_code=204)
async def delete_entry(
    project_id: str, entry_id: str, request: Request, identity: CurrentUser, db: DbConnection
) -> None:
    """Delete a file, or a folder with everything under it, immediately.
    One transaction: the owner check, then ``filestore.delete_entries`` —
    the attachment rows not sent yet that reference its versions, the entry
    (its subtree cascades; its versions are detached), the release of the
    detached versions no attachment references and the blobs nothing uses
    any more, the project's activity; then, after the commit, the blobs
    unlinked."""
    uid = identity.uid
    await projects.owned_project(project_id, identity, db)
    await db.execute("BEGIN IMMEDIATE")
    try:
        await projects.owned_entry(project_id, entry_id, identity, db)
        deleted = await filestore.delete_entries(
            db, project_id=project_id, uid=uid, entry_ids=[entry_id], now=_now()
        )
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    logger.info(
        "project entry %s deleted uid=%s project=%s entries=%d blobs=%d",
        entry_id,
        uid,
        project_id,
        deleted.entries,
        len(deleted.blobs),
    )
    if deleted.blobs:
        await asyncio.to_thread(
            filestore.unlink_blobs, request.app.state.settings.data_dir, list(deleted.blobs)
        )


# --- versions ------------------------------------------------------------------


async def _latest(db: aiosqlite.Connection, entry_id: str) -> aiosqlite.Row:
    async with db.execute(
        "SELECT * FROM project_file_versions WHERE entry_id = ? AND hidden_at IS NULL"
        " ORDER BY number DESC LIMIT 1",
        (entry_id,),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="file not found")
    return row


async def _file_version(
    project_id: str, file_id: str, version_id: str, identity: CurrentUser, db: aiosqlite.Connection
) -> tuple[aiosqlite.Row, aiosqlite.Row]:
    """The owned file and one of its visible versions, or 404 — a hidden
    version, another file's, another user's are all "version not found"."""
    await projects.owned_project(project_id, identity, db)
    entry = await projects.owned_entry(project_id, file_id, identity, db, kind="file")
    if filestore.is_id(version_id):
        async with db.execute(
            "SELECT * FROM project_file_versions WHERE id = ? AND entry_id = ?"
            " AND owner_uid = ? AND hidden_at IS NULL",
            (version_id, file_id, identity.uid),
        ) as cursor:
            version = await cursor.fetchone()
        if version is not None:
            return entry, version
    raise HTTPException(status_code=404, detail="version not found")


@router.get("/projects/{project_id}/files/{file_id}/versions")
async def list_versions(
    project_id: str,
    file_id: str,
    identity: CurrentUser,
    db: DbConnection,
    before: int | None = None,
) -> dict[str, Any]:
    """``{versions, more}``: the file's visible versions newest first,
    ``VERSIONS_PAGE`` at a time, ``before`` a version number to page back
    from. Each carries ``same_as_current`` (the latest's bytes),
    ``frees_bytes`` (its size when deleting it would free its bytes — no
    other version of the person's uses them and no sent attachment keeps
    it — else 0; always 0 for the latest) and ``chats_keeping`` (the chats
    sent it, which keep it when it is deleted)."""
    await projects.owned_project(project_id, identity, db)
    await projects.owned_entry(project_id, file_id, identity, db, kind="file")
    latest = await _latest(db, file_id)
    async with db.execute(
        "SELECT v.*, (SELECT COUNT(*) FROM project_file_versions w"
        "   WHERE w.owner_uid = v.owner_uid AND w.blob_id = v.blob_id AND w.id <> v.id)"
        "   AS sharing,"
        " (SELECT COUNT(DISTINCT m.conversation_id) FROM attachments a"
        "   JOIN messages m ON m.id = a.message_id WHERE a.version_id = v.id)"
        f"   AS chats_keeping{filestore.VERSION_EXTRA}"
        " FROM project_file_versions v WHERE v.entry_id = ? AND v.hidden_at IS NULL"
        " AND (? IS NULL OR v.number < ?) ORDER BY v.number DESC LIMIT ?",
        (file_id, before, before, filestore.VERSIONS_PAGE + 1),
    ) as cursor:
        rows = await cursor.fetchall()
    versions = []
    for row in rows[: filestore.VERSIONS_PAGE]:
        frees = row["id"] != latest["id"] and not row["sharing"] and not row["chats_keeping"]
        versions.append(
            filestore.version_out(
                row,
                same_as_current=row["blob_id"] == latest["blob_id"],
                frees_bytes=row["size"] if frees else 0,
                chats_keeping=row["chats_keeping"],
            )
        )
    return {"versions": versions, "more": len(rows) > filestore.VERSIONS_PAGE}


@router.get("/projects/{project_id}/files/{file_id}/versions/delete-summary")
async def older_versions_summary(
    project_id: str, file_id: str, older_than: str, identity: CurrentUser, db: DbConnection
) -> dict[str, int]:
    """``{versions, bytes, bytes_freed, chats_keeping}`` for the file's visible
    versions numbered below ``older_than``'s (``filestore.older_versions_summary``);
    404 ``version not found`` unless ``older_than`` is a visible version of it."""
    _, version = await _file_version(project_id, file_id, older_than, identity, db)
    return await filestore.older_versions_summary(db, file_id, version["number"], identity.uid)


@router.post(
    "/projects/{project_id}/files/{file_id}/versions/{version_id}/restore", status_code=201
)
async def restore_version(
    project_id: str, file_id: str, version_id: str, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """A new latest version on the same bytes as ``version_id`` — action
    ``restored``, ``restored_from`` its number, its reader fields copied —
    so it adds no bytes and passes even over the quota. 201 ``{entry}``;
    422 ``unchanged`` when those are already the latest's bytes, or
    ``too_many_versions``."""
    uid = identity.uid
    new_id = filestore.new_id()
    now = _now()
    await db.execute("BEGIN IMMEDIATE")
    try:
        _, source = await _file_version(project_id, file_id, version_id, identity, db)
        if (await _latest(db, file_id))["blob_id"] == source["blob_id"]:
            raise _error(422, "unchanged", "That version is the same as the current one.")
        cursor = await db.execute(
            "INSERT INTO project_file_versions (id, project_id, owner_uid, entry_id, number,"
            " blob_id, size, action, restored_from, reader, reader_note, reader_rev, format,"
            " text_encoding, text_chars, pdf_pages, image_width, image_height, created_at)"
            " SELECT ?, project_id, owner_uid, entry_id, (SELECT MAX(number)"
            "   FROM project_file_versions WHERE entry_id = ?) + 1, blob_id, size, 'restored',"
            " number, reader, reader_note, reader_rev, format, text_encoding, text_chars,"
            " pdf_pages, image_width, image_height, ?"
            " FROM project_file_versions WHERE id = ?"
            " AND (SELECT COUNT(*) FROM project_file_versions WHERE entry_id = ?) < ?"
            " AND (SELECT COUNT(*) FROM project_file_versions WHERE owner_uid = ?) < ?",
            (
                new_id,
                file_id,
                now,
                version_id,
                file_id,
                filestore.VERSIONS_PER_FILE_MAX,
                uid,
                filestore.VERSIONS_PER_PERSON_MAX,
            ),
        )
        if cursor.rowcount == 0:
            raise _too_many_versions(await _version_scope(db, file_id))
        await db.execute("UPDATE project_entries SET updated_at = ? WHERE id = ?", (now, file_id))
        await db.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    logger.info(
        "project version restored uid=%s project=%s entry=%s version=%s",
        uid,
        project_id,
        file_id,
        new_id,
    )
    row = await projects.owned_entry(project_id, file_id, identity, db)
    return {"entry": await filestore.entry_out(db, row)}


class TextEdit(BaseModel):
    text: str
    base_version_id: str


_BARE_CR = re.compile(r"\r(?!\n)")


def _edited_bytes(base: bytes, encoding: str, text: str) -> tuple[bytes, str] | str:
    """The new bytes for ``text`` on a stored text version: the encoding, BOM
    byte order and whole-file majority line ending of ``base``, ``(data,
    stored text)``; or why not — ``damaged`` (a strict decode failed) or
    ``bare_cr`` (the base has a carriage return not before a line feed,
    which the textarea would turn into line feeds). Synchronous."""
    try:
        decoded = filestore.decode_for_edit(base, encoding)
    except (UnicodeDecodeError, KeyError):
        return "damaged"
    if _BARE_CR.search(decoded.raw):
        return "bare_cr"
    stored = text if decoded.eol == "\n" else text.replace("\n", "\r\n")
    return filestore.encode_as(stored, encoding, decoded.byte_order), stored


@router.put("/projects/{project_id}/files/{file_id}/text")
async def edit_text(
    project_id: str,
    file_id: str,
    body: TextEdit,
    request: Request,
    response: Response,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Save ``text`` as the file's next version (action ``hand_edited``),
    made from ``base_version_id``, which must still be the latest visible
    version: else 409 ``changed_since`` with the ``entry`` as it is now.
    The text is normalised as a textarea's value is (CRLF, then any lone CR,
    to LF; nothing else) and stored in the base's encoding, BOM byte order
    and majority line ending. Text files of at most ``TEXT_PREVIEW_MAX_BYTES``
    before and after: 422 ``not_text``, ``too_large``, ``damaged``,
    ``bare_cr`` (a file with old Mac line breaks), ``bad_text`` (a NUL or a
    lone surrogate). The bytes are placed before any row names them; the
    rows go under ``BEGIN IMMEDIATE`` with Replace's gates (the quota, the
    version caps, the disk floor). 201 ``{outcome: "edited", entry}``; 200
    ``{outcome: "unchanged", entry}`` when the bytes equal the base's."""
    state = request.app.state
    settings = state.settings
    uid = identity.uid
    if filestore.text_ok(body.text) is not None:
        raise _error(422, "bad_text", "The text has a character a file can't store.")
    text = body.text.replace("\r\n", "\n").replace("\r", "\n")
    entry, base = await _file_version(project_id, file_id, body.base_version_id, identity, db)
    latest = await _latest(db, file_id)
    if latest["id"] != base["id"]:
        raise _changed_since(await filestore.entry_out(db, entry))
    max_bytes = filestore.TEXT_PREVIEW_MAX_BYTES
    if base["reader"] != "text":
        raise _error(422, "not_text", "Only text files can be edited.")
    if int(base["size"] or 0) > max_bytes:
        raise _error(422, "too_large", f"Files up to {_size(max_bytes)} can be edited.")
    path = _require_blob(settings.data_dir, base["blob_id"])
    encoding = base["text_encoding"] or "utf-8"
    try:
        base_bytes = await asyncio.to_thread(
            blobcrypt.read_bytes, path, filestore.sealing(project_id)
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="file not found") from None
    except blobcrypt.DamagedFile:
        raise _error(422, "damaged", "This file's stored copy can't be read as text.") from None
    made = await asyncio.to_thread(_edited_bytes, base_bytes, encoding, text)
    if made == "damaged":
        raise _error(422, "damaged", "This file's stored copy can't be read as text.")
    if made == "bare_cr":
        raise _error(422, "bare_cr", "This file uses old Mac line breaks; download it to edit it.")
    assert not isinstance(made, str)
    data, stored = made
    if len(data) > max_bytes:
        raise _error(422, "too_large", f"Files up to {_size(max_bytes)} can be edited.")
    if data == base_bytes:
        response.status_code = 200
        return {"outcome": "unchanged", "entry": await filestore.entry_out(db, entry)}
    caps = await limits.in_force(db, settings)
    min_free = caps["min_free_disk_mb"] * MIB
    if not filestore.disk_ok(settings.data_dir, state.store_uploads, min_free, extra=len(data)):
        raise _low_disk()
    fields = {
        "uid": uid,
        "project_id": project_id,
        "file_id": file_id,
        "base_id": base["id"],
        "data": data,
        "reader": filestore.text_reader(stored, encoding),
        "quota": caps["project_quota_mb"] * MIB,
    }
    # Shielded: a request that goes away never leaves placed bytes unjudged.
    version_id, row = await asyncio.shield(
        keyring.spawn(_store_edit(state, fields), [project_id])
    )
    logger.info(
        "project file edited uid=%s project=%s entry=%s version=%s size=%d encoding=%s",
        uid,
        project_id,
        file_id,
        version_id,
        len(data),
        encoding,
    )
    response.status_code = 201
    return {"outcome": "edited", "entry": await filestore.entry_out(db, row)}


def _changed_since(entry: dict[str, Any]) -> HTTPException:
    return _error(409, "changed_since", "This file changed since you started editing.", entry=entry)


async def _store_edit(state: State, fields: dict[str, Any]) -> tuple[str, aiosqlite.Row]:
    """The hand edit's bytes and rows on its own connection: the blob placed
    first, then the rows under ``BEGIN IMMEDIATE`` (the file still the
    latest's, the quota, the caps), then the bytes unlinked when no row
    names them (a dedup, a refusal), the live id released whatever happens."""
    data_dir: Path = state.settings.data_dir
    blob_id = filestore.new_id()
    state.store_live.add(blob_id)
    try:
        placed = await asyncio.to_thread(
            filestore.write_text_blob,
            data_dir,
            blob_id,
            fields["data"],
            deadline=math.inf,
            cancel=threading.Event(),
            project_id=fields["project_id"],
        )
        assert placed
        conn = await connect(db_path(data_dir))
        try:
            try:
                return await _edit_rows(conn, data_dir, fields, blob_id)
            finally:
                await filestore.drop_if_rowless(conn, data_dir, blob_id)
        finally:
            await conn.close()
    finally:
        state.store_live.discard(blob_id)


async def _edit_rows(
    conn: aiosqlite.Connection, data_dir: Path, fields: dict[str, Any], blob_id: str
) -> tuple[str, aiosqlite.Row]:
    uid, project_id, file_id = fields["uid"], fields["project_id"], fields["file_id"]
    data: bytes = fields["data"]
    now = _now()
    await conn.execute("BEGIN IMMEDIATE")
    try:
        if not await _count(
            conn, "SELECT COUNT(*) FROM projects WHERE id = ? AND owner_uid = ?", project_id, uid
        ):
            raise HTTPException(status_code=404, detail="project not found")
        async with conn.execute(
            "SELECT * FROM project_entries WHERE id = ? AND project_id = ? AND owner_uid = ?"
            " AND kind = 'file'",
            (file_id, project_id, uid),
        ) as cursor:
            entry = await cursor.fetchone()
        if entry is None:
            raise HTTPException(status_code=404, detail="file not found")
        if (await _latest(conn, file_id))["id"] != fields["base_id"]:
            raise _changed_since(await filestore.entry_out(conn, entry))
        try:
            chosen, _ = await filestore.choose_blob(
                conn,
                data_dir,
                uid=uid,
                blob_id=blob_id,
                sha256=hashlib.sha256(data).hexdigest(),
                size=len(data),
                quota=fields["quota"],
                now=now,
                project_id=project_id,
            )
            version_id, _ = await filestore.insert_version(
                conn,
                project_id=project_id,
                uid=uid,
                entry_id=file_id,
                blob_id=chosen,
                size=len(data),
                action="hand_edited",
                reader=fields["reader"],
                now=now,
            )
        except filestore.StoreRefused as refused:
            raise _refused(refused) from None
        await conn.execute("UPDATE project_entries SET updated_at = ? WHERE id = ?", (now, file_id))
        await conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    async with conn.execute("SELECT * FROM project_entries WHERE id = ?", (file_id,)) as cursor:
        row = await cursor.fetchone()
    return version_id, row


@router.delete("/projects/{project_id}/files/{file_id}/versions")
async def delete_older_versions(
    project_id: str,
    file_id: str,
    older_than: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, int]:
    """Every visible version numbered below ``older_than``'s — the version
    the client showed as current, so one that lands meanwhile stays —
    deleted, or hidden where a sent attachment references it
    (``delete_version``'s rule), in one transaction with
    ``release_versions`` and, when anything changed, the project's
    activity; the unlink after the commit. 200
    ``{removed}``; 404 ``version not found`` unless ``older_than`` is a
    visible version of the file. Numbers are never reused: the latest stays."""
    uid = identity.uid
    blob_ids: list[str] = []
    await db.execute("BEGIN IMMEDIATE")
    try:
        _, version = await _file_version(project_id, file_id, older_than, identity, db)
        older = (file_id, version["number"])
        await db.execute(
            "DELETE FROM attachments WHERE user_uid = ? AND message_id IS NULL"
            " AND version_id IN (SELECT id FROM project_file_versions"
            "   WHERE entry_id = ? AND hidden_at IS NULL AND number < ?)",
            (uid, *older),
        )
        cursor = await db.execute(
            "DELETE FROM project_file_versions WHERE entry_id = ? AND hidden_at IS NULL"
            " AND number < ? AND NOT EXISTS"
            " (SELECT 1 FROM attachments a WHERE a.version_id = project_file_versions.id)",
            older,
        )
        deleted = cursor.rowcount
        cursor = await db.execute(
            "UPDATE project_file_versions SET hidden_at = ?"
            " WHERE entry_id = ? AND hidden_at IS NULL AND number < ?",
            (_now(), *older),
        )
        hidden = cursor.rowcount
        if deleted or hidden:
            blob_ids = await filestore.release_versions(db, uid)
            await db.execute(
                "UPDATE projects SET updated_at = ? WHERE id = ?", (_now(), project_id)
            )
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    logger.info(
        "project older versions removed uid=%s project=%s entry=%s deleted=%d hidden=%d blobs=%d",
        uid,
        project_id,
        file_id,
        deleted,
        hidden,
        len(blob_ids),
    )
    if blob_ids:
        await asyncio.to_thread(
            filestore.unlink_blobs, request.app.state.settings.data_dir, blob_ids
        )
    return {"removed": deleted + hidden}


@router.delete("/projects/{project_id}/files/{file_id}/versions/{version_id}", status_code=204)
async def delete_version(
    project_id: str,
    file_id: str,
    version_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> None:
    """Delete an older version: 422 ``latest_version`` for the latest
    (delete the file instead). The attachment rows not sent yet that
    reference it go first; a version a sent attachment still references is
    hidden instead — gone from History, kept for that chat — and is 204
    either way. Then ``filestore.release_versions`` in the same
    transaction, and the freed blobs unlinked after the commit."""
    uid = identity.uid
    await db.execute("BEGIN IMMEDIATE")
    try:
        _, version = await _file_version(project_id, file_id, version_id, identity, db)
        if (await _latest(db, file_id))["id"] == version["id"]:
            raise _error(
                422,
                "latest_version",
                "The current version can't be deleted. Delete the file instead.",
            )
        await db.execute(
            "DELETE FROM attachments WHERE user_uid = ? AND message_id IS NULL"
            " AND version_id = ?",
            (uid, version_id),
        )
        cursor = await db.execute(
            "DELETE FROM project_file_versions WHERE id = ? AND NOT EXISTS"
            " (SELECT 1 FROM attachments a WHERE a.version_id = project_file_versions.id)",
            (version_id,),
        )
        hidden = cursor.rowcount == 0
        if hidden:
            await db.execute(
                "UPDATE project_file_versions SET hidden_at = ? WHERE id = ?", (_now(), version_id)
            )
        blob_ids = await filestore.release_versions(db, uid)
        await db.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (_now(), project_id))
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    logger.info(
        "project version %s %s uid=%s project=%s blobs=%d",
        version_id,
        "hidden" if hidden else "deleted",
        uid,
        project_id,
        len(blob_ids),
    )
    if blob_ids:
        await asyncio.to_thread(
            filestore.unlink_blobs, request.app.state.settings.data_dir, blob_ids
        )


# --- attaching -------------------------------------------------------------------
# A version attached to a message not sent yet: rows that reference it and
# own no bytes (their pictures are attachment copies), checked here against
# the target model before anything is read.

# Unsent top-level attachment rows made from project files, per person.
STAGED_VERSION_ROWS_MAX = 256
ATTACH_LOW_DISK_MESSAGE = (
    "The server is low on disk space, so files can't be attached. Tell the admin."
)


class AttachIn(BaseModel):
    """``{conversation_id}`` — a chat of the project — or ``{endpoint_id,
    model}`` for the project's new-chat page."""

    conversation_id: str | None = None
    endpoint_id: str | None = None
    model: str | None = None


def _attach_failed() -> HTTPException:
    return _error(422, "attach_failed", "This file couldn't be prepared for the model.")


def _not_readable(note: str | None) -> HTTPException:
    return _error(
        422, "not_readable", "No model can read this file: it is stored only.", reader_note=note
    )


def _too_many_pages(name: str, pages: int, cap: int) -> HTTPException:
    return _error(
        422,
        "too_many_pages",
        f"“{name}” has {pages:,} pages; at most {cap:,} can be attached (the page limit).",
        pages=pages,
        max_pages=cap,
    )


def _over_budget(name: str, image_bytes: int, max_image_bytes: int) -> HTTPException:
    return _error(
        422,
        "images_over_budget",
        f"“{name}” comes to {_size(image_bytes)} as pictures, more than this server can send"
        f" in one message ({_size(max_image_bytes)}).",
        image_bytes=image_bytes,
        max_image_bytes=max_image_bytes,
    )


def _check_window(name: str, tokens: int, pages: int | None, model_row: aiosqlite.Row) -> None:
    """The file alone against the model's window less the reply's
    reservation — the Simple upload's rule; 422 naming the numbers."""
    context_length = int(model_row["context_length"])
    reserved = int(model_row["max_output_tokens"]) + upstream.CLAMP_MARGIN_TOKENS
    room = context_length - reserved
    if tokens <= room:
        return
    if pages is None:
        subject = f"“{name}” is"
    else:
        subject = f"“{name}”'s {pages:,} {'page is' if pages == 1 else 'pages are'}"
    raise _error(
        422,
        "too_big_for_model",
        f"{subject} about {tokens:,} tokens, but this model has room for {room:,}: its"
        f" {context_length:,}-token context minus the {reserved:,} tokens reserved for the"
        " reply.",
        tokens=tokens,
        room=room,
        context_length=context_length,
        reserved=reserved,
    )


def _attach_label(segments: Sequence[str]) -> str:
    """The model-visible name: the file's path in the project; past
    ``FILENAME_MAX_CHARS``, ``…/`` and the most trailing segments that fit,
    so the file name itself is never cut."""
    whole = "/".join(segments)
    top = attachments.FILENAME_MAX_CHARS
    if len(whole) <= top:
        return whole
    kept = [segments[-1]]
    for segment in reversed(segments[:-1]):
        if len("…/" + "/".join([segment, *kept])) > top:
            break
        kept.insert(0, segment)
    label = "…/" + "/".join(kept)
    return label if len(label) <= top else segments[-1]


async def _check_staged(db: aiosqlite.Connection, uid: str) -> None:
    staged = await _count(
        db,
        "SELECT COUNT(*) FROM attachments WHERE user_uid = ? AND message_id IS NULL"
        " AND version_id IS NOT NULL AND source_id IS NULL",
        uid,
    )
    if staged >= STAGED_VERSION_ROWS_MAX:
        raise _error(
            422,
            "too_many_staged",
            f"You have {STAGED_VERSION_ROWS_MAX} attachments waiting in messages not sent"
            " yet. Send some, or wait a day for unsent ones to clear.",
            max=STAGED_VERSION_ROWS_MAX,
        )


def _require_copy_room(request: Request, caps: dict[str, int], extra: int) -> None:
    state = request.app.state
    if not filestore.disk_ok(
        state.settings.data_dir, state.store_uploads, caps["min_free_disk_mb"] * MIB, extra=extra
    ):
        raise _error(507, "low_disk", ATTACH_LOW_DISK_MESSAGE)


async def _image_copy(
    request: Request, uid: str, blob_id: str, dim: int, caps: dict[str, int], project_id: str
) -> tuple[Path, int, bool]:
    """The image copy (reused, touched, or made): ``(path, bytes, made)``.
    A copy gone between being found and measured is made once more."""
    data_dir = request.app.state.settings.data_dir
    path = await asyncio.to_thread(copies.image_file, data_dir, blob_id, dim)
    made = False
    for _ in range(2):
        if path is None:
            _require_copy_room(request, caps, copies.COPY_IMAGE_EXTRA)
            try:
                path, made = await copies.ensure_image(request.app, uid, blob_id, dim, project_id)
            except Exception as exc:  # noqa: BLE001 — any decoder failure is "couldn't prepare"
                logger.info("project attach failed blob=%s (%s)", blob_id, type(exc).__name__)
                raise _attach_failed() from None
        try:
            return path, path.stat().st_size, made
        except FileNotFoundError:
            path = None
    raise _attach_failed()


async def _pdf_copy(
    request: Request,
    uid: str,
    version: aiosqlite.Row,
    name: str,
    dim: int,
    caps: dict[str, int],
    max_image_bytes: int,
    project_id: str,
) -> tuple[int, list[tuple[Path, int]]]:
    """Every page's copy (a complete set reused and touched, or a strict
    render): ``(pages, [(path, bytes)])``. A render settles the person's
    unprobed versions of the blob — the page count, or ``stored`` with a
    note for an encrypted or unreadable file; one over ``max_image_bytes``
    is never installed. A set gone meanwhile is rendered once more."""
    data_dir = request.app.state.settings.data_dir
    blob_id, known, cap = version["blob_id"], version["pdf_pages"], caps["pdf_max_pages"]
    for _ in range(2):
        meta = await asyncio.to_thread(copies.set_meta, data_dir, blob_id, dim)
        pages = None
        if (
            meta is not None
            and meta["pages"] <= cap
            and known in (None, meta["pages"])
            and await asyncio.to_thread(copies.complete_set, data_dir, blob_id, dim, meta["pages"])
        ):
            pages = meta["pages"]
        else:
            _require_copy_room(request, caps, min(known or cap, cap) * copies.PAGE_EXTRA)
            try:
                made = await copies.render_for_attach(
                    request.app, uid, blob_id, dim, cap, max_image_bytes, known, project_id
                )
            except pdf.PdfRefused as exc:
                if exc.code == "too_many_pages":
                    await _settle_pdf(data_dir, uid, blob_id, pages=exc.pages)
                    raise _too_many_pages(name, exc.pages, cap) from None
                note = "pdf_encrypted" if exc.code == "encrypted" else "pdf_unreadable"
                await _settle_pdf(data_dir, uid, blob_id, note=note)
                raise _not_readable(note) from None
            except (pdf.PdfWorkerFailed, OSError, blobcrypt.DamagedFile) as exc:
                logger.info("project attach failed blob=%s (%s)", blob_id, type(exc).__name__)
                raise _attach_failed() from None
            pages = made["pages"]
            if not made["installed"]:
                raise _over_budget(name, made["bytes"], max_image_bytes)
        if known is None:
            await _settle_pdf(data_dir, uid, blob_id, pages=pages)
            known = pages
        try:
            return pages, await asyncio.to_thread(copies.set_files, data_dir, blob_id, dim, pages)
        except FileNotFoundError:
            continue
    raise _attach_failed()


@router.post("/projects/{project_id}/files/{file_id}/versions/{version_id}/attach", status_code=201)
async def attach_version(
    project_id: str,
    file_id: str,
    version_id: str,
    body: AttachIn,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Attach a visible version of the file to a message not sent yet — in
    the project's chat ``conversation_id``, or on the new-chat page for
    ``{endpoint_id, model}``. 201: the upload shape (``token_estimate``,
    ``context_length``; ``pages`` for a PDF) with ``project``.

    In order, nothing read or rendered before the copies: the file and
    version (404); exactly one target (422 ``bad_target``), a chat of THIS
    project (404 ``conversation not found``) and an enabled model (404
    ``model not found``); a reader — stored only is 422 ``not_readable``,
    an image or a PDF for a model without vision 422 ``no_vision``; the
    file alone against the window less the reply's reservation (422
    ``too_big_for_model``, the page count when known); text within the
    upload cap in force (422 ``too_big_to_attach``); a PDF within the page
    cap when its count is known (422 ``too_many_pages``); fewer than
    ``STAGED_VERSION_ROWS_MAX`` unsent top-level rows of the person's (422
    ``too_many_staged``), so no copy is made for that refusal. Then its
    pictures at ``max_image_dim`` (``bungalow.copies``): reused, or made
    after the free-disk floor (507 ``low_disk``) — a PDF strictly, settling
    its page count (or ``stored`` with a note); a render failure is 422
    ``attach_failed``; pictures past what one message can send are 422
    ``images_over_budget`` and never installed. Then, in one transaction,
    the version, the chat and the staged cap re-checked, and the rows: one
    per text or image, a PDF's document and one per page — each column
    written once, ``filename`` the file's path at attach time. Not project
    activity."""
    uid = identity.uid
    state = request.app.state
    settings = state.settings
    entry, version = await _file_version(project_id, file_id, version_id, identity, db)
    conversation_id = body.conversation_id or None
    if conversation_id is not None and not body.endpoint_id and not body.model:
        async with db.execute(
            "SELECT endpoint_id, model FROM conversations"
            " WHERE id = ? AND user_uid = ? AND project_id = ?",
            (conversation_id, uid, project_id),
        ) as cursor:
            chat = await cursor.fetchone()
        if chat is None:
            raise HTTPException(status_code=404, detail="conversation not found")
        endpoint_id, model = chat["endpoint_id"], chat["model"]
    elif conversation_id is None and body.endpoint_id and body.model:
        endpoint_id, model = body.endpoint_id, body.model
    else:
        raise _error(422, "bad_target", "Name a chat, or a model for a new chat.")
    async with db.execute(
        "SELECT context_length, max_output_tokens, vision, picture_tokens FROM model_settings"
        " WHERE endpoint_id = ? AND model = ? AND enabled = 1",
        (endpoint_id, model),
    ) as cursor:
        model_row = await cursor.fetchone()
    if model_row is None:
        raise HTTPException(status_code=404, detail="model not found")

    reader, name = version["reader"], entry["name"]
    if reader not in ("text", "image", "pdf"):
        raise _not_readable(version["reader_note"])
    if reader != "text" and not model_row["vision"]:
        message = "This model can't see images"
        if reader == "pdf":
            message += ", so it can't read PDF pages"
        raise _error(422, "no_vision", message + ".")
    caps = await limits.in_force(db, settings)
    known = version["pdf_pages"] if reader == "pdf" else None
    # A picture counts what it costs this model, as the send reckons it.
    per_picture = attachments.picture_cost(model_row)
    if reader == "text":
        tokens = math.ceil((version["text_chars"] or 0) / attachments.CHARS_PER_TOKEN)
        _check_window(name, tokens, None, model_row)
        max_bytes = caps["max_upload_mb"] * MIB
        if version["size"] > max_bytes:
            raise _error(
                422,
                "too_big_to_attach",
                f"“{name}” is {_size(version['size'])}; at most {_size(max_bytes)} of text can"
                " be attached.",
                size=version["size"],
                max_bytes=max_bytes,
            )
    elif reader == "image":
        _check_window(name, per_picture, None, model_row)
    elif known is not None:
        _check_window(name, known * per_picture, known, model_row)
        if known > caps["pdf_max_pages"]:
            raise _too_many_pages(name, known, caps["pdf_max_pages"])
    await _check_staged(db, uid)

    dim = settings.max_image_dim
    blob_id = version["blob_id"]
    max_image_bytes = sendgate.gate.max_image_bytes()
    image: tuple[Path, int] | None = None
    pages: list[tuple[Path, int]] = []
    if reader == "image":
        path, size, made = await _image_copy(request, uid, blob_id, dim, caps, project_id)
        if size > max_image_bytes:
            if made:
                with contextlib.suppress(OSError):
                    path.unlink()
            raise _over_budget(name, size, max_image_bytes)
        image = (path, size)
    elif reader == "pdf":
        count, pages = await _pdf_copy(
            request, uid, version, name, dim, caps, max_image_bytes, project_id
        )
        if known is None:
            _check_window(name, count * per_picture, count, model_row)
        total = sum(size for _, size in pages)
        if total > max_image_bytes:
            raise _over_budget(name, total, max_image_bytes)

    row_id = filestore.new_id()
    now = attachments.now_iso()
    await db.execute("BEGIN IMMEDIATE")
    try:
        async with db.execute(
            "SELECT e.name, e.parent_id FROM project_file_versions v"
            " JOIN project_entries e ON e.id = v.entry_id"
            " WHERE v.id = ? AND v.entry_id = ? AND v.owner_uid = ? AND v.hidden_at IS NULL",
            (version_id, file_id, uid),
        ) as cursor:
            current = await cursor.fetchone()
        if current is None:
            raise HTTPException(status_code=404, detail="version not found")
        if conversation_id is not None:
            async with db.execute(
                "SELECT 1 FROM conversations WHERE id = ? AND user_uid = ? AND project_id = ?",
                (conversation_id, uid, project_id),
            ) as cursor:
                if await cursor.fetchone() is None:
                    raise HTTPException(status_code=404, detail="conversation not found")
        await _check_staged(db, uid)
        folders = await filestore.folder_path(db, project_id, current["parent_id"])
        label = _attach_label([*(folder["name"] for folder in folders), current["name"]])
        label = codec.seal(project_id, label)
        sealed_for = filestore.sealing(project_id)
        insert = (
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, token_estimate, created_at, source_id, page, version_id, copy_dim,"
            " sealed_for) VALUES (?, NULL, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)"
        )
        if reader == "text":
            await db.execute(
                insert,
                (
                    row_id,
                    uid,
                    "text",
                    label,
                    "text/plain",
                    version["size"],
                    tokens,
                    now,
                    None,
                    None,
                    version_id,
                    None,
                    sealed_for,
                ),
            )
        elif image is not None:
            await db.execute(
                insert,
                (
                    row_id,
                    uid,
                    "image",
                    label,
                    copies.mime_of(image[0]),
                    image[1],
                    per_picture,
                    now,
                    None,
                    None,
                    version_id,
                    dim,
                    sealed_for,
                ),
            )
        else:
            last = current["name"]
            stem = last[:-4] if last.lower().endswith(".pdf") else last
            await db.execute(
                insert,
                (
                    row_id,
                    uid,
                    "document",
                    label,
                    "application/pdf",
                    version["size"],
                    len(pages) * per_picture,
                    now,
                    None,
                    None,
                    version_id,
                    dim,
                    sealed_for,
                ),
            )
            await db.executemany(
                insert,
                [
                    (
                        filestore.new_id(),
                        uid,
                        "image",
                        codec.seal(project_id, f"{stem} p{number}{path.suffix}"),
                        copies.mime_of(path),
                        size,
                        per_picture,
                        now,
                        row_id,
                        number,
                        version_id,
                        dim,
                        sealed_for,
                    )
                    for number, (path, size) in enumerate(pages, start=1)
                ],
            )
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    async with db.execute(
        f"SELECT {attachments.ATTACHMENT_ROW}{attachments.LATEST_COLS} FROM attachments a"
        f"{attachments.VERSION_JOIN}{attachments.LATEST_JOIN}"
        " WHERE a.user_uid = ? AND (a.id = ? OR a.source_id = ?)"
        " ORDER BY a.source_id IS NOT NULL, a.page",
        (uid, row_id, row_id),
    ) as cursor:
        rows = await cursor.fetchall()
    logger.info(
        "project attach uid=%s project=%s version=%s kind=%s pages=%d bytes=%d",
        uid,
        project_id,
        version_id,
        rows[0]["kind"],
        len(pages),
        sum(row["size"] for row in rows if row["kind"] != "document"),
    )
    out: dict[str, Any] = {
        **attachments.rows_out(rows[:1])[0],
        "token_estimate": rows[0]["token_estimate"],
        "context_length": model_row["context_length"],
    }
    if reader == "pdf":
        out["pages"] = [{"id": row["id"], "page": row["page"]} for row in rows[1:]]
    return out


# --- download and previews -----------------------------------------------------
# Every route resolves the owned file and a visible version of it (404
# otherwise) and answers with Cache-Control: private, no-store. Previews are
# renditions in cache/previews, keyed by blob; a miss renders as its own
# task (gates.shared) that every viewer awaits shielded, so a viewer that
# leaves never kills a render another waits on, and the cache fills either
# way.

NO_STORE_HEADERS = {"Cache-Control": "private, no-store"}
PREVIEW_LOW_DISK_MESSAGE = (
    "The server is low on disk space, so previews are paused. Download the file to view it."
)


def _no_preview(reader: str) -> HTTPException:
    return _error(
        422, "no_preview", "This file has no preview. Download it to view it.", reader=reader
    )


def _preview_failed() -> HTTPException:
    return _error(
        422, "preview_failed", "The preview couldn't be made. Download the file to view it."
    )


def _require_blob(data_dir: Path, blob_id: str) -> Path:
    path = filestore.blob_path(data_dir, blob_id)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    return path


def _require_cache_room(request: Request, caps: dict[str, int]) -> None:
    state = request.app.state
    if not filestore.disk_ok(
        state.settings.data_dir, state.store_uploads, caps["min_free_disk_mb"] * MIB
    ):
        raise _error(507, "low_disk", PREVIEW_LOW_DISK_MESSAGE)


async def _keep_cache_in_budget(state: State) -> None:
    """Before a render: when the running figure — the janitor's measurement
    plus what renders have written since (what a rendition replaces isn't
    taken off) — is past ``CACHE_BUDGET_BYTES``, the janitor's eviction runs
    now, off the loop, and what it measures becomes the figure."""
    janitor = state.store_janitor
    if janitor["cache_reckoned"] > filestore.CACHE_BUDGET_BYTES:
        janitor["cache_reckoned"] = await asyncio.to_thread(
            filestore.evict_cache, state.settings.data_dir
        )


def _inline_name(name: str, suffix: str) -> str:
    dot = name.rfind(".")
    return (name[:dot] if dot > 0 else name) + suffix


@router.get("/projects/{project_id}/files/{file_id}/versions/{version_id}/download")
async def download_version(
    project_id: str,
    file_id: str,
    version_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> Response:
    """The version's bytes as ``application/octet-stream``, always
    ``Content-Disposition: attachment`` (never a declared or sniffed type,
    so nothing renders in the browser) — named as the file for the latest
    version, ``stem (version N)ext`` for an older one. Range requests are
    served."""
    entry, version = await _file_version(project_id, file_id, version_id, identity, db)
    path = _require_blob(request.app.state.settings.data_dir, version["blob_id"])
    latest = await _latest(db, file_id)
    name = (
        entry["name"]
        if version["id"] == latest["id"]
        else filestore.version_name(entry["name"], version["number"])
    )
    headers = {
        **NO_STORE_HEADERS,
        "Content-Disposition": attachments.content_disposition("attachment", name),
    }
    return serving.file_response(
        request, path, project_id, media_type="application/octet-stream", headers=headers
    )


@router.get("/projects/{project_id}/files/{file_id}/versions/{version_id}/text")
async def text_preview(
    project_id: str,
    file_id: str,
    version_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """A reader-``text`` version as JSON (never a document the browser
    renders): ``{text, truncated, chars_total}`` — the first
    ``TEXT_PREVIEW_MAX_BYTES`` in the version's own encoding, cut on a
    character boundary. 422 ``no_preview`` for any other reader."""
    _, version = await _file_version(project_id, file_id, version_id, identity, db)
    if version["reader"] != "text":
        raise _no_preview(version["reader"])
    path = _require_blob(request.app.state.settings.data_dir, version["blob_id"])
    try:
        text, truncated = await asyncio.to_thread(
            filestore.read_text_preview, path, version["text_encoding"], project_id
        )
    except (OSError, UnicodeDecodeError, KeyError):
        raise _preview_failed() from None
    return {"text": text, "truncated": truncated, "chars_total": version["text_chars"]}


# The static preview of a page or drawing (``main.PREVIEW_HEADERS`` ride
# every response at its path). The name decides the type, never the bytes.
PREVIEW_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".svg": "image/svg+xml; charset=utf-8",
}
# What loads each: a page only in the app's sandboxed frame, a drawing only
# as an image.
PREVIEW_DESTINATIONS = {".html": "iframe", ".htm": "iframe", ".svg": "image"}
PREVIEW_MAX_BYTES = filestore.TEXT_PREVIEW_MAX_BYTES
# Shown inside the frame by a browser that sends no Sec-Fetch-Dest: the
# frame's opaque origin hides the status from the app, so the body says it.
FRAMED_ONLY_PAGE = b"<p>Preview needs an https:// address and a current browser. Use Source.</p>"
# A start tag a browser opens is ``<`` + its name + whitespace, ``/`` or
# ``>``; renamed to ``wbr`` — void, renders nothing, inert in SVG — with no
# parser involved. The hint tags: a meta refresh, a link's prefetch or
# preconnect (which the policy doesn't reliably govern), a base. The frame
# tags: a frame's navigation opens a connection before the policy refuses
# it, and a srcdoc document (entity-encoded, so no pattern can see inside
# it) could carry hint tags of its own. The link tags (``a``, ``area``): a
# click navigates the frame, a connection to the model's chosen host before
# the policy refuses it; renamed, a link's text still shows and goes nowhere.
_HINT_TAGS = re.compile(
    rb"(?i)<(meta|link|base|iframe|frame|object|embed|portal|fencedframe|a|area)(?=[\s/>])"
)


def neutralise_hint_tags(page: bytes) -> bytes:
    """Every ``<meta``, ``<link``, ``<base``, ``<iframe``, ``<frame``,
    ``<object``, ``<embed``, ``<portal``, ``<fencedframe``, ``<a`` and
    ``<area`` start renamed ``<wbr data-x="…"``, the rest of the bytes as
    they were."""
    return _HINT_TAGS.sub(rb'<wbr data-x="\1"', page)


def _preview_refused(reason: str, message: str) -> HTTPException:
    return _error(422, "no_preview", message, reason=reason)


def _preview_bytes(path: Path, encoding: str, project_id: str | None = None) -> bytes | None:
    """The whole text as UTF-8, or None past ``PREVIEW_MAX_BYTES``."""
    out = bytearray()
    for chunk in filestore.iter_utf8(path, encoding, project_id):
        out += chunk
        if len(out) > PREVIEW_MAX_BYTES:
            return None
    return bytes(out)


@router.get("/projects/{project_id}/files/{file_id}/versions/{version_id}/preview")
async def version_preview(
    project_id: str,
    file_id: str,
    version_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> Response:
    """A reader-``text`` version of a file named ``.html``/``.htm``
    (``text/html``) or ``.svg`` (``image/svg+xml``) — the file's current
    name decides, never its bytes — as UTF-8 for the file viewer's static
    preview, under the security headers' one named exception (sandboxed,
    nothing loaded). A page only for ``Sec-Fetch-Dest: iframe``, a drawing
    only for ``image``: anything else — a top-level open, or a browser that
    sends no such header — gets 422 with a fixed one-line HTML page, which a
    frame shows. A page's hint, frame and link tags (``<meta``, ``<link``,
    ``<base``, ``<iframe``, ``<frame``, ``<a``, ``<area`` and the like) are
    renamed first
    (``neutralise_hint_tags``). 422 ``no_preview`` JSON with
    ``reason`` ``type`` (another reader or name) or ``too_large`` (past
    ``PREVIEW_MAX_BYTES`` as UTF-8); ``preview_failed`` for bytes that don't
    decode. Writes nothing; previewing is not activity."""
    entry, version = await _file_version(project_id, file_id, version_id, identity, db)
    name = entry["name"]
    dot = name.rfind(".")
    suffix = name[dot:].lower() if dot > 0 and name[dot:].isascii() else ""
    if version["reader"] != "text" or suffix not in PREVIEW_TYPES:
        raise _preview_refused("type", "Only web pages and SVG drawings have a preview.")
    if request.headers.get("sec-fetch-dest", "").strip().lower() != PREVIEW_DESTINATIONS[suffix]:
        return Response(
            FRAMED_ONLY_PAGE,
            status_code=422,
            media_type="text/html; charset=utf-8",
            headers=NO_STORE_HEADERS,
        )
    path = _require_blob(request.app.state.settings.data_dir, version["blob_id"])
    try:
        data = await asyncio.to_thread(
            _preview_bytes, path, version["text_encoding"] or "", project_id
        )
    except (OSError, UnicodeDecodeError, KeyError):
        raise _preview_failed() from None
    if data is None:
        raise _preview_refused(
            "too_large", "This file is too large to preview. Download it to view it."
        )
    media_type = PREVIEW_TYPES[suffix]
    if media_type.startswith("text/html"):
        data = neutralise_hint_tags(data)
    headers = {
        **NO_STORE_HEADERS,
        "Content-Disposition": attachments.content_disposition("inline", name),
    }
    return Response(data, media_type=media_type, headers=headers)


async def _render_image(
    request: Request, uid: str, blob_id: str, max_dim: int, project_id: str
) -> Path:
    state = request.app.state
    async with gates.decode_gate(request.app, uid):
        path = await gates.in_pool(
            gates.TRANSCODE_POOL,
            filestore.write_image_rendition,
            state.settings.data_dir,
            blob_id,
            max_dim,
            project_id,
        )
    state.store_janitor["cache_reckoned"] += path.stat().st_size
    return path


@router.get("/projects/{project_id}/files/{file_id}/versions/{version_id}/image")
async def image_preview(
    project_id: str,
    file_id: str,
    version_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> Response:
    """A reader-``image`` version downscaled to ``max_image_dim`` and
    re-encoded (PNG, or JPEG for a JPEG) — server-made bytes, served
    inline. A miss decodes on the transcode pool under the person's decode
    gate, after evicting when the cache is past its budget; 507
    ``low_disk`` when the cache can't be written, 422
    ``preview_failed`` when the image doesn't decode, ``no_preview`` for
    any other reader."""
    entry, version = await _file_version(project_id, file_id, version_id, identity, db)
    if version["reader"] != "image":
        raise _no_preview(version["reader"])
    state = request.app.state
    data_dir, max_dim = state.settings.data_dir, state.settings.max_image_dim
    blob_id = version["blob_id"]
    path = await asyncio.to_thread(filestore.image_rendition, data_dir, blob_id, max_dim)
    if path is None:
        _require_blob(data_dir, blob_id)
        _require_cache_room(request, await limits.in_force(db, state.settings))
        await _keep_cache_in_budget(state)
        try:
            path = await gates.shared(
                state,
                ("image", blob_id, max_dim),
                functools.partial(
                    _render_image, request, identity.uid, blob_id, max_dim, project_id
                ),
                projects=[project_id],
            )
        except Exception as exc:  # noqa: BLE001 — any decoder failure is "no preview"
            logger.info("project image preview failed blob=%s (%s)", blob_id, type(exc).__name__)
            raise _preview_failed() from None
    headers = {
        **NO_STORE_HEADERS,
        "Content-Disposition": attachments.content_disposition(
            "inline", _inline_name(entry["name"], path.suffix)
        ),
    }
    media_type = "image/jpeg" if path.suffix == ".jpg" else "image/png"
    return serving.file_response(
        request, path, project_id, media_type=media_type, headers=headers
    )


async def _settle_pdf(
    data_dir: Path, uid: str, blob_id: str, *, pages: int | None = None, note: str | None = None
) -> None:
    """Complete the person's versions of these bytes that were never
    probed: their page count, or — encrypted, unreadable — ``stored`` with
    the note. Derived fields only; its own connection, since the viewer
    that asked may be gone."""
    conn = await connect(db_path(data_dir))
    try:
        if note is None:
            await conn.execute(
                "UPDATE project_file_versions SET pdf_pages = ? WHERE owner_uid = ?"
                " AND blob_id = ? AND reader = 'pdf' AND pdf_pages IS NULL",
                (pages, uid, blob_id),
            )
        else:
            await conn.execute(
                "UPDATE project_file_versions SET reader = 'stored', reader_note = ?"
                " WHERE owner_uid = ? AND blob_id = ? AND reader = 'pdf'",
                (note, uid, blob_id),
            )
        await conn.commit()
    finally:
        await conn.close()


async def _render_pdf(
    request: Request, uid: str, blob_id: str, max_dim: int, cap: int, project_id: str
) -> dict[str, int]:
    """The first ``cap`` pages into the cache — fewer when they pass
    ``PREVIEW_SET_MAX_BYTES`` — under the person's decode gate, then the
    app-wide render gate (the attachment route's order), so one person's
    renders queue behind each other and never hold both render slots."""
    state = request.app.state
    data_dir = state.settings.data_dir
    async with gates.decode_gate(request.app, uid), gates.render_gate(request.app):
        scratch = await asyncio.to_thread(filestore.new_pdf_scratch, data_dir, blob_id)
        try:
            rendered, total = await pdf.render_file_first(
                filestore.blob_path(data_dir, blob_id),
                scratch,
                max_dim=max_dim,
                max_pages=cap,
                max_bytes=filestore.PREVIEW_SET_MAX_BYTES,
                project_id=filestore.sealing(project_id),
            )
            written = await asyncio.to_thread(
                filestore.install_pdf_set, data_dir, blob_id, max_dim, cap, scratch, rendered, total
            )
            state.store_janitor["cache_reckoned"] += written
        except pdf.PdfRefused as exc:
            shutil.rmtree(scratch, ignore_errors=True)
            refused = exc
        except BaseException:
            shutil.rmtree(scratch, ignore_errors=True)
            raise
        else:
            refused = None
    if refused is not None:
        note = "pdf_encrypted" if refused.code == "encrypted" else "pdf_unreadable"
        await _settle_pdf(data_dir, uid, blob_id, note=note)
        logger.info("project pdf preview refused blob=%s (%s)", blob_id, refused.code)
        raise refused
    await _settle_pdf(data_dir, uid, blob_id, pages=total)
    return {"pages": rendered, "total": total}


@router.get("/projects/{project_id}/files/{file_id}/versions/{version_id}/pages")
async def pdf_pages(
    project_id: str,
    file_id: str,
    version_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """A reader-``pdf`` version's first pages, rendered (the page cap in
    force, ``pdf_max_pages``, bounds the render, and so does
    ``PREVIEW_SET_MAX_BYTES``: a longer or heavier PDF previews its first
    N): ``{pages, total, limited}`` — ``limited`` when fewer than all were
    rendered — the pages then at ``…/pages/{n}``. Past the cache's budget
    a miss evicts first. The first render completes a PDF never probed — its
    page count, or, encrypted or unreadable, ``stored`` with its note and
    422 ``no_preview {reader: "stored"}``. 422 ``preview_failed`` when the
    worker fails (the version is left as it was), 507 ``low_disk``."""
    _, version = await _file_version(project_id, file_id, version_id, identity, db)
    if version["reader"] != "pdf":
        raise _no_preview(version["reader"])
    state = request.app.state
    data_dir, max_dim = state.settings.data_dir, state.settings.max_image_dim
    caps = await limits.in_force(db, state.settings)
    cap = caps["pdf_max_pages"]
    blob_id = version["blob_id"]
    meta = await asyncio.to_thread(filestore.pdf_rendition, data_dir, blob_id, max_dim, cap)
    if meta is None:
        _require_blob(data_dir, blob_id)
        _require_cache_room(request, caps)
        await _keep_cache_in_budget(state)
        try:
            meta = await gates.shared(
                state,
                ("pdf", blob_id, max_dim, cap),
                functools.partial(
                    _render_pdf, request, identity.uid, blob_id, max_dim, cap, project_id
                ),
                projects=[project_id],
            )
        except pdf.PdfRefused:
            raise _no_preview("stored") from None
        except (pdf.PdfWorkerFailed, OSError) as exc:
            logger.info("project pdf preview failed blob=%s (%s)", blob_id, type(exc).__name__)
            raise _preview_failed() from None
    elif version["pdf_pages"] is None:
        await _settle_pdf(data_dir, identity.uid, blob_id, pages=meta["total"])
    pages, total = meta["pages"], meta["total"]
    return {"pages": pages, "total": total, "limited": pages < total}


@router.get("/projects/{project_id}/files/{file_id}/versions/{version_id}/pages/{page}")
async def pdf_page(
    project_id: str,
    file_id: str,
    version_id: str,
    page: int,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> Response:
    """One rendered page (1-based), inline; 404 when out of range or not
    rendered at the page cap in force (``…/pages`` renders)."""
    entry, version = await _file_version(project_id, file_id, version_id, identity, db)
    state = request.app.state
    cap = (await limits.in_force(db, state.settings))["pdf_max_pages"]
    path = None
    if version["reader"] == "pdf":
        path = await asyncio.to_thread(
            filestore.pdf_page,
            state.settings.data_dir,
            version["blob_id"],
            state.settings.max_image_dim,
            cap,
            page,
        )
    if path is None:
        raise HTTPException(status_code=404, detail="page not found")
    headers = {
        **NO_STORE_HEADERS,
        "Content-Disposition": attachments.content_disposition(
            "inline", _inline_name(entry["name"], f" p{page}{path.suffix}")
        ),
    }
    media_type = "image/jpeg" if path.suffix == ".jpg" else "image/png"
    return serving.file_response(
        request, path, project_id, media_type=media_type, headers=headers
    )
