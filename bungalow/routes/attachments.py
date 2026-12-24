"""Attachment upload and serving. Storage, sniffing and transcoding live
in ``bungalow.attachments``; this module is the HTTP surface. A row made
from a project file owns no bytes: the GET serves what the model saw from
the version it references (``bungalow.copies`` for pictures).

Isolation: the GET filters by ``user_uid`` — another user's attachment is
indistinguishable from a missing one (404, never 403), matching the
conversation routes. While Project Mode is off the GET refuses a row sent
in a project chat and any row that references a project file version (403
``project_mode_off``, checked after the ownership 404); the upload names a
model, not a chat, and never notices the switch.
"""

import asyncio
import contextlib
import functools
import os
import shutil
import urllib.parse
from collections.abc import AsyncIterator
from pathlib import PurePosixPath
from typing import Any
from uuid import uuid4

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from bungalow import (
    attachments,
    codec,
    copies,
    filestore,
    gates,
    keyring,
    limits,
    modes,
    pdf,
    projects,
    serving,
    upstream,
)
from bungalow.db import DbConnection
from bungalow.gates import (
    TRANSCODE_POOL,
    BodyOverLimit,
    BodyStalled,
    bounded_stream,
    decode_gate,
    render_gate,
)
from bungalow.identity import CurrentUser
from bungalow.log import logger

router = APIRouter(prefix="/api")

# Multipart framing plus the two small form fields ride on top of the file cap.
FORM_OVERHEAD_BYTES = 64 * 1024
# M8.11: a body that sends nothing for this long is dropped (408) — a
# stalled upload held a read slot for as long as it liked before. One that
# keeps trickling under the limit still can, but only its user's one slot.
UPLOAD_IDLE_TIMEOUT_S = 30.0
READ_CHUNK_BYTES = 64 * 1024
# Shared browsers: served bytes must never land in a cache the next
# user of the same browser can read.
NO_STORE_HEADERS = {"Cache-Control": "private, no-store"}

# Upload bodies being READ at once, app-wide (M8.8): a body peaks at ~2× its
# size while read. The count and the factor live in limits.py, where the
# send budget subtracts them (M8.10). The per-user decode gate
# (gates.decode_gate) covers the decode, not the read.
UPLOAD_CONCURRENCY = limits.UPLOAD_CONCURRENCY


def _upload_gate(request: Request) -> asyncio.Semaphore:
    """``UPLOAD_CONCURRENCY`` bodies in memory at once, from their first byte
    until they are stored, lazily created under the running loop like the
    other gates."""
    gate = getattr(request.app.state, "upload_gate", None)
    if gate is None:
        gate = request.app.state.upload_gate = asyncio.Semaphore(UPLOAD_CONCURRENCY)
    return gate


# Others' uploads may each be a PDF being rendered: a wait is normal, an open
# one is not.
UPLOAD_WAIT_S = 120.0


@contextlib.asynccontextmanager
async def _upload_place(request: Request, uid: str) -> AsyncIterator[None]:
    """The person's own turn, then one of the app's places; 503
    ``uploads_busy`` when none frees up."""
    async with _upload_slot(request, uid):
        gate = _upload_gate(request)
        try:
            await asyncio.wait_for(gate.acquire(), UPLOAD_WAIT_S)
        except TimeoutError:
            raise HTTPException(
                status_code=503,
                detail="The server is busy with other uploads — try again in a moment",
                headers={"Retry-After": "30"},
            ) from None
        try:
            yield
        finally:
            gate.release()


def _require_disk(request: Request, min_free_mb: int, size: int) -> None:
    """507 ``low_disk`` when writing ``size`` bytes — twice, with as much
    again as a margin — would leave less than the floor free once the
    project uploads in flight are reserved."""
    state = request.app.state
    if not filestore.disk_ok(
        state.settings.data_dir, state.store_uploads, min_free_mb * filestore.MIB, extra=2 * size
    ):
        raise HTTPException(
            status_code=507, detail={"error": "low_disk", "message": filestore.LOW_DISK_MESSAGE}
        )


def _upload_slot(request: Request, uid: str) -> asyncio.Semaphore:
    """M8.11: one upload per user at a time, read to stored, so one user
    can hold at most one of the ``UPLOAD_CONCURRENCY`` app-wide slots.
    Same registry pattern as the decode gate."""
    slots: dict[str, asyncio.Semaphore] = request.app.state.upload_slots
    slot = slots.get(uid)
    if slot is None:
        slot = slots[uid] = asyncio.Semaphore(1)
    return slot


async def _parse_form(request: Request, cap: int, cap_mb: int) -> Any:
    limit = cap + FORM_OVERHEAD_BYTES
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        # An honest oversize client is refused without reading; a lying one
        # meets the counter in gates.bounded_stream.
        raise HTTPException(status_code=413, detail=f"file exceeds the {cap_mb} MB upload limit")
    parser = MultiPartParser(
        request.headers,
        bounded_stream(request, limit, UPLOAD_IDLE_TIMEOUT_S, floor_bps=filestore.UPLOAD_FLOOR_BPS),
        max_files=1,
        max_fields=4,
    )
    try:
        return await parser.parse()
    except BodyOverLimit:
        raise HTTPException(
            status_code=413, detail=f"file exceeds the {cap_mb} MB upload limit"
        ) from None
    except BodyStalled:
        logger.info("upload dropped: stalled")
        raise HTTPException(
            status_code=408,
            detail="upload stalled: the connection is too slow or was lost",
        ) from None
    except (MultiPartException, ValueError):
        # ValueError: python-multipart's own parse errors (a raw CR/LF inside
        # a header, say) escape Starlette's wrapper uncaught.
        raise HTTPException(status_code=400, detail="malformed multipart body") from None
    except ClientDisconnect:
        # The client went away mid-body (a cancelled upload, a model switch
        # with one pending). This is the one route that reads its body by
        # hand, so nothing upstream turns it into a 4xx: without this it is
        # a 500 plus an ERROR traceback for every user cancel.
        logger.info("upload aborted by the client")
        raise HTTPException(status_code=400, detail="upload aborted") from None


async def _read_upload(upload: UploadFile, cap: int, cap_mb: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    try:
        while chunk := await upload.read(READ_CHUNK_BYTES):
            total += len(chunk)
            if total > cap:
                raise HTTPException(
                    status_code=413, detail=f"file exceeds the {cap_mb} MB upload limit"
                )
            chunks.append(chunk)
    finally:
        await upload.close()
    return b"".join(chunks)


@router.post("/attachments", status_code=201)
async def upload_attachment(
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Upload one attachment for a later send. ``multipart/form-data`` with
    ``file``, ``endpoint_id`` and ``model`` (the pair must name an ENABLED
    model_settings row → 404 otherwise; 422 when a field is missing).

    The body is read in chunks against ``BUNGALOW_MAX_UPLOAD_MB`` (Content-
    Length is not trusted) → 413 over the cap; a client that disconnects
    mid-body gets a quiet 400 ("upload aborted"). Bytes are sniffed, never
    the extension or Content-Type: ``attachments.sniff`` on the default pool
    classifies, then an image — which needs the model's ``vision`` flag (422
    "This model can't see images", refused before any decode) — is decoded
    and re-encoded by ``attachments.decode_image`` on the
    ``gates.TRANSCODE_CONCURRENCY``-thread pool, one decode per user at a time.
    Text is strict UTF-8; its ``ceil(chars/4)`` estimate (an image's is the
    model's ``attachments.picture_cost``) must fit ``context_length −
    (max_output_tokens + upstream.CLAMP_MARGIN_TOKENS)`` — the reservation
    the send gate makes (422 naming the numbers); a decompression bomb is
    413; anything else 415 whose message names what the bytes were recognised
    as (HEIC/HEIF, PDF, an Office package, a ZIP, UTF-16 —
    ``attachments.UnsupportedType``) and the way out. An empty file is 422.
    Before anything is written, 507 ``{error: "low_disk"}`` when the file
    (twice, with as much again as a margin) would leave less than the
    admin's free-disk floor (``filestore.disk_ok``).

    The file is durable on disk (temp + fsync + rename, server-named under
    ``attachments/{uid segment}/``) before its row is inserted; an insert
    failure removes the file. 201 → ``{id, kind, filename (client's, display
    only, control characters stripped), mime, size (stored bytes),
    token_estimate, context_length}``. The row stays unlinked
    (``message_id IS NULL``) until a send claims it; the 24h janitor removes
    uploads that never are. ``project`` is always null here (a row made
    from a project file comes from the attach route).
    """
    settings = request.app.state.settings
    # M8.7/M8.8: the caps in force — the admin's override or the env default,
    # clamped to what the container's memory allows — read per upload.
    caps = await limits.in_force(db, settings)
    cap_mb: int = caps["max_upload_mb"]
    cap = cap_mb * 1024 * 1024
    async with _upload_place(request, identity.uid):
        form = await _parse_form(request, cap, cap_mb)
        upload = form.get("file")
        endpoint_id = form.get("endpoint_id")
        model = form.get("model")
        if (
            not isinstance(upload, UploadFile)
            or not isinstance(endpoint_id, str)
            or not endpoint_id
            or not isinstance(model, str)
            or not model
        ):
            raise HTTPException(
                status_code=422, detail="fields file, endpoint_id and model are required"
            )
        data = await _read_upload(upload, cap, cap_mb)
        # Inside the gate: a body waiting for its decode is held in memory,
        # and only this many may be.
        return await _store_upload(
            request, db, identity.uid, data, upload.filename, endpoint_id, model, caps, None
        )


async def _read_raw(request: Request, cap: int, cap_mb: int) -> bytes:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > cap:
        raise HTTPException(status_code=413, detail=f"file exceeds the {cap_mb} MB upload limit")
    chunks: list[bytes] = []
    try:
        async for chunk in bounded_stream(
            request, cap, UPLOAD_IDLE_TIMEOUT_S, floor_bps=filestore.UPLOAD_FLOOR_BPS
        ):
            chunks.append(chunk)
    except BodyOverLimit:
        raise HTTPException(
            status_code=413, detail=f"file exceeds the {cap_mb} MB upload limit"
        ) from None
    except BodyStalled:
        raise HTTPException(
            status_code=408,
            detail="upload stalled: the connection is too slow or was lost",
        ) from None
    except ClientDisconnect:
        raise HTTPException(status_code=400, detail="upload aborted") from None
    return b"".join(chunks)


def _header(request: Request, name: str) -> str:
    try:
        return urllib.parse.unquote(request.headers.get(name, ""), errors="strict")
    except UnicodeDecodeError:
        raise HTTPException(status_code=422, detail=f"{name} is not valid") from None


@router.post(
    "/projects/{project_id}/attachments",
    status_code=201,
    dependencies=[Depends(modes.require_project_mode)],
)
async def upload_project_attachment(
    project_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """An attachment for a chat of an encrypted project: a raw
    ``application/octet-stream`` body (``X-Bungalow-Upload: 1``) with the
    name, endpoint and model URI-encoded in ``X-Bungalow-Filename``,
    ``X-Bungalow-Endpoint`` and ``X-Bungalow-Model``. Raw, so the plaintext
    is never spooled to a temporary file; the same checks and answer as
    ``POST /api/attachments``, every file sealed and the row's ``filename``
    sealed, ``sealed_for`` the project (only its chats can claim it). 404
    for a project not the person's, 409 ``use_plain_upload`` for a plain
    one, 423 while locked."""
    await projects.owned_project(project_id, identity, db)
    if not codec.is_encrypted(project_id):
        raise HTTPException(status_code=409, detail={"error": "use_plain_upload"})
    keyring.key_for(project_id)
    endpoint_id = _header(request, "x-bungalow-endpoint")
    model = _header(request, "x-bungalow-model")
    filename = _header(request, "x-bungalow-filename")
    if not endpoint_id or not model:
        raise HTTPException(status_code=422, detail="endpoint and model are required")
    settings = request.app.state.settings
    caps = await limits.in_force(db, settings)
    cap_mb: int = caps["max_upload_mb"]
    cap = cap_mb * 1024 * 1024
    async with _upload_place(request, identity.uid):
        data = await _read_raw(request, cap, cap_mb)
        return await _store_upload(
            request, db, identity.uid, data, filename, endpoint_id, model, caps, project_id
        )


async def _store_upload(
    request: Request,
    db: aiosqlite.Connection,
    uid: str,
    data: bytes,
    raw_filename: str | None,
    endpoint_id: str,
    model: str,
    caps: dict[str, int],
    sealed_for: str | None,
) -> dict[str, Any]:
    """The upload's checks and storage, whichever way its body came."""
    settings = request.app.state.settings
    if not data:
        raise HTTPException(status_code=422, detail="file is empty")

    cursor = await db.execute(
        "SELECT context_length, max_output_tokens, vision, picture_tokens FROM model_settings"
        " WHERE endpoint_id = ? AND model = ? AND enabled = 1",
        (endpoint_id, model),
    )
    model_row = await cursor.fetchone()
    if model_row is None:
        raise HTTPException(status_code=404, detail="model not found")

    try:
        sniffed = await asyncio.to_thread(attachments.sniff, data)
    except attachments.ImageTooLarge as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from None
    except attachments.UnsupportedType as exc:
        raise HTTPException(status_code=415, detail=str(exc)) from None
    if isinstance(sniffed, attachments.PendingPdf):
        return await _store_pdf(
            request, db, uid, raw_filename, sniffed.data, model_row, caps, sealed_for
        )
    if isinstance(sniffed, attachments.Processed):
        processed = sniffed
    else:
        if not model_row["vision"]:
            sniffed.close()
            raise HTTPException(status_code=422, detail="This model can't see images")
        async with decode_gate(request.app, uid):
            try:
                processed = await gates.in_pool(
                    TRANSCODE_POOL,
                    functools.partial(
                        attachments.decode_image, sniffed, max_dim=settings.max_image_dim
                    ),
                )
            except attachments.ImageTooLarge as exc:
                raise HTTPException(status_code=413, detail=str(exc)) from None
            except attachments.UnsupportedType as exc:
                raise HTTPException(status_code=415, detail=str(exc)) from None

    # An image counts what a picture costs this model, as the send reckons it.
    token_estimate = (
        attachments.picture_cost(model_row)
        if processed.kind == "image"
        else processed.token_estimate
    )
    # The send gate's reservation (M5.2: the one cap plus the clamp margin).
    reserved = model_row["max_output_tokens"] + upstream.CLAMP_MARGIN_TOKENS
    budget = model_row["context_length"] - reserved
    if token_estimate > budget:
        raise HTTPException(
            status_code=422,
            detail=(
                f"This file is about {token_estimate} tokens, but this model"
                f" has room for {budget}: its {model_row['context_length']}-token"
                f" context minus the {reserved} tokens reserved for the reply."
            ),
        )

    _require_disk(request, caps["min_free_disk_mb"], len(processed.data))
    attachment_id = uuid4().hex
    stored_path = attachments.new_stored_path(uid, attachment_id, processed.extension)
    filename = attachments.sanitize_filename(raw_filename)
    await asyncio.to_thread(
        attachments.write_file, settings.data_dir, stored_path, processed.data, sealed_for
    )
    try:
        await db.execute(
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, token_estimate, created_at, sealed_for)"
            " VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                attachment_id,
                uid,
                processed.kind,
                codec.seal(sealed_for, filename),
                processed.mime,
                len(processed.data),
                stored_path,
                token_estimate,
                attachments.now_iso(),
                sealed_for,
            ),
        )
        await db.commit()
    except BaseException:
        # No row means the janitor can never find this file: remove it now.
        await asyncio.to_thread(attachments.delete_files, settings.data_dir, [stored_path])
        raise
    logger.info(
        "attachment stored id=%s uid=%s kind=%s size=%d",
        attachment_id,
        uid,
        processed.kind,
        len(processed.data),
    )
    return {
        "id": attachment_id,
        "kind": processed.kind,
        "filename": filename,
        "mime": processed.mime,
        "size": len(processed.data),
        "source_id": None,
        "page": None,
        "project": None,
        "token_estimate": token_estimate,
        "context_length": model_row["context_length"],
    }


def _pdf_refusal(exc: pdf.PdfRefused, max_pages: int) -> HTTPException:
    if exc.code == "encrypted":
        return HTTPException(
            status_code=415, detail="this PDF needs a password — remove it and attach again"
        )
    if exc.code == "too_many_pages":
        # Not the count: a header can claim any number.
        return HTTPException(
            status_code=413,
            detail=f"this PDF has more than {max_pages} pages, the limit",
        )
    return HTTPException(status_code=415, detail="this PDF could not be rendered")


async def _store_pdf(
    request: Request,
    db: aiosqlite.Connection,
    uid: str,
    raw_filename: str | None,
    data: bytes,
    model_row: aiosqlite.Row,
    caps: dict[str, int],
    sealed_for: str | None = None,
) -> dict[str, Any]:
    """M8.6: a PDF for a vision model. Rendered by ``pdf.render_pages`` (a
    limited child process, under the per-user decode gate AND an app-wide
    ``RENDER_CONCURRENCY`` gate) into one image per page at ``max_image_dim``
    — PNG for a light page, JPEG for a heavy one; the page count is bounded
    by ``max_pages`` (the admin-adjustable cap, 413) and the token gate
    charges the model's ``attachments.picture_cost`` per page
    (422 with the numbers). Stored as one ``document`` row — the original
    bytes, for download, never sent — plus one ``image`` row per page with
    ``source_id``/``page``, all files durable before any row is inserted,
    all removed if the insert fails. 201 → the document's upload shape plus
    ``pages: [{id, page}]``; a send names the document id alone and the
    server links its pages with it. Refused before anything is stored:
    a non-vision model (422), a password (415), an unrenderable file (415);
    and before any file is written, low disk (507)."""
    settings = request.app.state.settings
    max_pages = caps["pdf_max_pages"]
    if not model_row["vision"]:
        raise HTTPException(
            status_code=422, detail="This model can't see images, so it can't read PDF pages"
        )
    if sealed_for is not None:
        return await _store_sealed_pdf(
            request, db, uid, raw_filename, data, model_row, caps, sealed_for
        )
    async with decode_gate(request.app, uid), render_gate(request.app):
        try:
            pages = await pdf.render_pages(
                data, max_dim=settings.max_image_dim, max_pages=max_pages
            )
        except pdf.PdfRefused as exc:
            raise _pdf_refusal(exc, max_pages) from None
    per_page = attachments.picture_cost(model_row)
    token_estimate = len(pages) * per_page
    reserved = model_row["max_output_tokens"] + upstream.CLAMP_MARGIN_TOKENS
    budget = model_row["context_length"] - reserved
    if token_estimate > budget:
        raise HTTPException(
            status_code=422,
            detail=(
                f"This PDF's {len(pages)} pages are about {token_estimate} tokens, but this"
                f" model has room for {budget}: its {model_row['context_length']}-token"
                f" context minus the {reserved} tokens reserved for the reply."
            ),
        )
    _require_disk(
        request, caps["min_free_disk_mb"], len(data) + sum(len(page.data) for page in pages)
    )
    filename = attachments.sanitize_filename(raw_filename)
    stem = filename[:-4] if filename.lower().endswith(".pdf") else filename
    document_id = uuid4().hex
    document_path = attachments.new_stored_path(uid, document_id, "pdf")
    page_rows: list[tuple[str, str, pdf.RenderedPage, int]] = []
    for index, rendered in enumerate(pages, start=1):
        page_id = uuid4().hex
        stored = attachments.new_stored_path(uid, page_id, rendered.extension)
        page_rows.append((page_id, stored, rendered, index))
    written: list[str] = []
    try:
        await asyncio.to_thread(attachments.write_file, settings.data_dir, document_path, data)
        written.append(document_path)
        for _, stored_path, rendered, _ in page_rows:
            await asyncio.to_thread(
                attachments.write_file, settings.data_dir, stored_path, rendered.data
            )
            written.append(stored_path)
        now = attachments.now_iso()
        await db.execute(
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, token_estimate, created_at)"
            " VALUES (?, NULL, ?, 'document', ?, 'application/pdf', ?, ?, ?, ?)",
            (document_id, uid, filename, len(data), document_path, token_estimate, now),
        )
        for page_id, stored_path, rendered, index in page_rows:
            await db.execute(
                "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
                " stored_path, token_estimate, created_at, source_id, page)"
                " VALUES (?, NULL, ?, 'image', ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    page_id,
                    uid,
                    f"{stem} p{index}.{rendered.extension}",
                    rendered.mime,
                    len(rendered.data),
                    stored_path,
                    per_page,
                    now,
                    document_id,
                    index,
                ),
            )
        await db.commit()
    except BaseException:
        await asyncio.to_thread(attachments.delete_files, settings.data_dir, written)
        raise
    logger.info(
        "attachment stored id=%s uid=%s kind=document pages=%d size=%d",
        document_id,
        uid,
        len(pages),
        len(data),
    )
    return {
        "id": document_id,
        "kind": "document",
        "filename": filename,
        "mime": "application/pdf",
        "size": len(data),
        "source_id": None,
        "page": None,
        "project": None,
        "token_estimate": token_estimate,
        "context_length": model_row["context_length"],
        "pages": [{"id": page_id, "page": index} for page_id, _, _, index in page_rows],
    }


def _token_gate(model_row: aiosqlite.Row, pages: int, per_page: int) -> int:
    token_estimate = pages * per_page
    reserved = model_row["max_output_tokens"] + upstream.CLAMP_MARGIN_TOKENS
    budget = model_row["context_length"] - reserved
    if token_estimate > budget:
        raise HTTPException(
            status_code=422,
            detail=(
                f"This PDF's {pages} pages are about {token_estimate} tokens, but this"
                f" model has room for {budget}: its {model_row['context_length']}-token"
                f" context minus the {reserved} tokens reserved for the reply."
            ),
        )
    return token_estimate


async def _store_sealed_pdf(
    request: Request,
    db: aiosqlite.Connection,
    uid: str,
    raw_filename: str | None,
    data: bytes,
    model_row: aiosqlite.Row,
    caps: dict[str, int],
    project_id: str,
) -> dict[str, Any]:
    """``_store_pdf`` for an encrypted project: the document is written
    sealed first and is the render's source; the worker seals each page in
    a scratch folder beside it, and the pages are renamed into place. No
    plaintext reaches a temporary file."""
    settings = request.app.state.settings
    data_dir = settings.data_dir
    max_pages = caps["pdf_max_pages"]
    _require_disk(request, caps["min_free_disk_mb"], len(data))
    filename = attachments.sanitize_filename(raw_filename)
    stem = filename[:-4] if filename.lower().endswith(".pdf") else filename
    document_id = uuid4().hex
    document_path = attachments.new_stored_path(uid, document_id, "pdf")
    written: list[str] = []
    try:
        source = await asyncio.to_thread(
            attachments.write_file, data_dir, document_path, data, project_id
        )
        written.append(document_path)
        scratch = source.parent / f".tmp-{uuid4().hex}"
        await asyncio.to_thread(scratch.mkdir)
        try:
            async with decode_gate(request.app, uid), render_gate(request.app):
                try:
                    rendered = await pdf.render_sealed(
                        source,
                        scratch,
                        max_dim=settings.max_image_dim,
                        max_pages=max_pages,
                        project_id=project_id,
                    )
                except pdf.PdfRefused as exc:
                    raise _pdf_refusal(exc, max_pages) from None
            per_page = attachments.picture_cost(model_row)
            token_estimate = _token_gate(model_row, len(rendered), per_page)
            sizes = [size for _, size in rendered]
            _require_disk(request, caps["min_free_disk_mb"], sum(sizes))
            page_rows: list[tuple[str, str, str, int, int]] = []
            for index, (path, size) in enumerate(rendered, start=1):
                page_id = uuid4().hex
                extension = path.suffix.lstrip(".")
                stored = attachments.new_stored_path(uid, page_id, extension)
                target = attachments.stored_file(data_dir, stored)
                await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
                await asyncio.to_thread(os.replace, path, target)
                written.append(stored)
                page_rows.append((page_id, stored, extension, size, index))
        finally:
            await asyncio.to_thread(shutil.rmtree, scratch, True)
        now = attachments.now_iso()
        await db.execute(
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, token_estimate, created_at, sealed_for)"
            " VALUES (?, NULL, ?, 'document', ?, 'application/pdf', ?, ?, ?, ?, ?)",
            (
                document_id,
                uid,
                codec.seal(project_id, filename),
                len(data),
                document_path,
                token_estimate,
                now,
                project_id,
            ),
        )
        for page_id, stored_path, extension, size, index in page_rows:
            await db.execute(
                "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
                " stored_path, token_estimate, created_at, source_id, page, sealed_for)"
                " VALUES (?, NULL, ?, 'image', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    page_id,
                    uid,
                    codec.seal(project_id, f"{stem} p{index}.{extension}"),
                    "image/jpeg" if extension == "jpg" else "image/png",
                    size,
                    stored_path,
                    per_page,
                    now,
                    document_id,
                    index,
                    project_id,
                ),
            )
        await db.commit()
    except BaseException:
        await asyncio.to_thread(attachments.delete_files, data_dir, written)
        raise
    logger.info(
        "attachment stored id=%s uid=%s kind=document pages=%d size=%d sealed",
        document_id,
        uid,
        len(page_rows),
        len(data),
    )
    return {
        "id": document_id,
        "kind": "document",
        "filename": filename,
        "mime": "application/pdf",
        "size": len(data),
        "source_id": None,
        "page": None,
        "project": None,
        "token_estimate": token_estimate,
        "context_length": model_row["context_length"],
        "pages": [{"id": row[0], "page": row[4]} for row in page_rows],
    }


COPY_LOW_DISK_MESSAGE = (
    "The server is low on disk space, so this picture can't be made again. Tell the admin."
)


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="attachment not found")


async def _version_response(
    request: Request, db: aiosqlite.Connection, uid: str, row: aiosqlite.Row
) -> Response:
    """What a row made from a project file sent, from the version it
    references (hidden and detached ones included): an image or a page as
    its copy, inline — made again when missing; text as the UTF-8 the model
    saw, streamed, as an attachment; a PDF's document as the original bytes,
    ``application/octet-stream``, as an attachment."""
    data_dir = request.app.state.settings.data_dir
    name = PurePosixPath(row["filename"]).name or row["filename"]
    headers = dict(NO_STORE_HEADERS)
    if row["kind"] == "image":
        try:
            path = await asyncio.to_thread(copies.row_copy, data_dir, row)
        except ValueError:
            raise _not_found() from None
        if path is None:
            # A page brings its document's other pages along: one render
            # for the set a viewer is about to page through.
            wanted: list[Any] = [row]
            if row["source_id"] is not None:
                cursor = await db.execute(
                    "SELECT a.id, a.kind, a.source_id, a.page, a.copy_dim, a.size,"
                    " v.blob_id AS v_blob, v.project_id AS v_project"
                    f" FROM attachments a{attachments.VERSION_JOIN}"
                    " WHERE a.source_id = ? AND a.user_uid = ?",
                    (row["source_id"], uid),
                )
                wanted = list(await cursor.fetchall()) or [row]
            caps = await limits.in_force(db, request.app.state.settings)
            remade = await copies.remake(
                request.app,
                uid,
                wanted,
                min_free_bytes=caps["min_free_disk_mb"] * filestore.MIB,
            )
            path = await asyncio.to_thread(copies.row_copy, data_dir, row)
            if path is None and remade.low_disk:
                raise HTTPException(
                    status_code=507,
                    detail={"error": "low_disk", "message": COPY_LOW_DISK_MESSAGE},
                )
            if path is None:
                raise _not_found()
        headers["Content-Disposition"] = attachments.content_disposition("inline", name)
        return serving.file_response(
            request, path, row["v_project"], media_type=copies.mime_of(path), headers=headers
        )
    try:
        blob = filestore.blob_path(data_dir, row["v_blob"])
    except ValueError:
        raise _not_found() from None
    if not blob.is_file():
        raise _not_found()
    headers["Content-Disposition"] = attachments.content_disposition("attachment", name)
    project_id = row["v_project"]
    if row["kind"] == "document":
        return serving.file_response(
            request, blob, project_id, media_type="application/octet-stream", headers=headers
        )
    encoding = row["v_encoding"]
    if encoding == "utf-8":
        return serving.file_response(
            request, blob, project_id, media_type="text/plain; charset=utf-8", headers=headers
        )
    try:
        chunks = filestore.iter_utf8(blob, encoding, project_id)
    except KeyError:
        raise _not_found() from None
    return StreamingResponse(
        serving.in_threads(chunks), media_type="text/plain; charset=utf-8", headers=headers
    )


@router.get("/attachments/{attachment_id}")
async def get_attachment(
    attachment_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> Response:
    """The stored bytes, owner only (404 otherwise — not-found and not-yours
    are the same answer). Images: their re-encoded mime, ``Content-Disposition:
    inline``. Text: ``text/plain; charset=utf-8``, ``attachment`` — never
    rendered by the browser. Filename via ``filename*=UTF-8''`` plus an ASCII
    fallback with CR/LF/quotes stripped. ``Cache-Control: private, no-store``
    (shared browsers). While Project Mode is off: 403 ``project_mode_off``
    for a row linked to a message in a project chat, and for any row with a
    ``version_id`` (a project file's bytes), sent or not. Once past that, a
    row made from a project file is served from its version
    (``_version_response``): its picture made again when missing (507
    ``low_disk`` below the free-disk floor), text streamed as the UTF-8 the
    model saw, a PDF only as ``application/octet-stream``."""
    cursor = await db.execute(
        "SELECT a.*, c.project_id AS chat_project_id, v.blob_id AS v_blob,"
        " v.project_id AS v_project, v.text_encoding AS v_encoding FROM attachments a"
        " LEFT JOIN messages m ON m.id = a.message_id"
        " LEFT JOIN conversations c ON c.id = m.conversation_id"
        f"{attachments.VERSION_JOIN}"
        " WHERE a.id = ? AND a.user_uid = ?",
        (attachment_id, identity.uid),
    )
    row = await cursor.fetchone()
    if row is None:
        raise _not_found()
    project_bound = row["chat_project_id"] is not None or row["version_id"] is not None
    if project_bound and not await modes.project_on(db):
        raise modes.refusal()
    if row["version_id"] is not None:
        return await _version_response(request, db, identity.uid, row)
    try:
        path = attachments.stored_file(request.app.state.settings.data_dir, row["stored_path"])
    except ValueError:
        # A row pointing outside the root is never served, whatever wrote it.
        raise HTTPException(status_code=404, detail="attachment not found") from None
    if not path.is_file():
        raise HTTPException(status_code=404, detail="attachment not found")
    disposition = "inline" if row["kind"] == "image" else "attachment"
    headers = {
        **NO_STORE_HEADERS,
        "Content-Disposition": attachments.content_disposition(disposition, row["filename"]),
    }
    return serving.file_response(
        request, path, row["sealed_for"], media_type=row["mime"], headers=headers
    )
