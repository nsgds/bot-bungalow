"""Attachment upload and serving. Storage, sniffing and transcoding live
in ``bungalow.attachments``; this module is the HTTP surface.

Isolation: the GET filters by ``user_uid`` — another user's attachment is
indistinguishable from a missing one (404, never 403), matching the
conversation routes.
"""

import asyncio
import functools
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import uuid4

import aiosqlite
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from bungalow import attachments, limits, pdf, upstream
from bungalow.db import DbConnection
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

# How many Pillow DECODES may run at once. Each can peak at a few hundred MB
# under ``attachments.MAX_IMAGE_PIXELS`` (compose.yml's memory limit is sized
# to this count), and asyncio's default executor would otherwise run
# min(32, ncpu + 4) of them — one user looping curl on a near-cap image could
# take the host's memory, not just the app's. A dedicated pool rather than a
# Semaphore: it bounds by construction and binds to no event loop. Only
# ``attachments.decode_image`` goes through it: classification (``sniff`` —
# a header parse or a UTF-8 check) and the file writes run on the default
# pool, so a text upload never queues behind other users' decodes, and
# ``_decode_gate`` admits one decode per user, so one user's burst holds at
# most one of the two workers.
TRANSCODE_CONCURRENCY = 2
# Upload bodies being READ at once, app-wide (M8.8): a body peaks at ~2× its
# size while read. The count and the factor live in limits.py, where the
# send budget subtracts them (M8.10). The per-user decode gate below covers
# the decode, not the read.
UPLOAD_CONCURRENCY = limits.UPLOAD_CONCURRENCY
_TRANSCODE_POOL = ThreadPoolExecutor(
    max_workers=TRANSCODE_CONCURRENCY, thread_name_prefix="transcode"
)


def _upload_gate(request: Request) -> asyncio.Semaphore:
    """``UPLOAD_CONCURRENCY`` bodies being read at once, lazily created under
    the running loop like the other gates."""
    gate = getattr(request.app.state, "upload_gate", None)
    if gate is None:
        gate = request.app.state.upload_gate = asyncio.Semaphore(UPLOAD_CONCURRENCY)
    return gate


def _upload_slot(request: Request, uid: str) -> asyncio.Semaphore:
    """M8.11: one upload body being read per user at a time, so one user
    can hold at most one of the ``UPLOAD_CONCURRENCY`` app-wide slots.
    Same registry pattern as the decode gate."""
    slots: dict[str, asyncio.Semaphore] = request.app.state.upload_slots
    slot = slots.get(uid)
    if slot is None:
        slot = slots[uid] = asyncio.Semaphore(1)
    return slot


def _decode_gate(request: Request, uid: str) -> asyncio.Semaphore:
    """At most one decode in flight per user: a ``Semaphore(1)`` per uid on
    ``app.state.decode_gates``, created lazily under the app's running loop
    (a Semaphore binds to the loop it is first contended on, so a module-
    level registry would go stale across the per-test loops). The registry
    grows with the distinct uids seen since startup — proxy-asserted, not
    attacker-chosen — and is not pruned."""
    gates: dict[str, asyncio.Semaphore] = request.app.state.decode_gates
    gate = gates.get(uid)
    if gate is None:
        gate = gates[uid] = asyncio.Semaphore(1)
    return gate


class _BodyStalled(Exception):
    pass


class _BodyTooLarge(Exception):
    """Raised from inside the bounded body stream; mapped to 413 by the caller."""


async def _bounded_stream(request: Request, limit: int) -> AsyncIterator[bytes]:
    # Counts bytes actually received — Content-Length is never consulted for
    # acceptance, so a client lying low still stops at the cap.
    total = 0
    chunks = request.stream().__aiter__()
    while True:
        try:
            chunk = await asyncio.wait_for(chunks.__anext__(), UPLOAD_IDLE_TIMEOUT_S)
        except StopAsyncIteration:
            return
        except TimeoutError:
            raise _BodyStalled from None
        total += len(chunk)
        if total > limit:
            raise _BodyTooLarge
        yield chunk


async def _parse_form(request: Request, cap: int, cap_mb: int) -> Any:
    limit = cap + FORM_OVERHEAD_BYTES
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        # An honest oversize client is refused without reading; a lying one
        # meets the counter in _bounded_stream.
        raise HTTPException(status_code=413, detail=f"file exceeds the {cap_mb} MB upload limit")
    parser = MultiPartParser(
        request.headers, _bounded_stream(request, limit), max_files=1, max_fields=4
    )
    try:
        return await parser.parse()
    except _BodyTooLarge:
        raise HTTPException(
            status_code=413, detail=f"file exceeds the {cap_mb} MB upload limit"
        ) from None
    except _BodyStalled:
        logger.info("upload dropped: no data for %.0f s", UPLOAD_IDLE_TIMEOUT_S)
        raise HTTPException(
            status_code=408,
            detail=f"upload stalled: no data arrived for {UPLOAD_IDLE_TIMEOUT_S:.0f} seconds",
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
    ``TRANSCODE_CONCURRENCY``-thread pool, one decode per user at a time.
    Text is strict UTF-8; its ``ceil(chars/4)`` estimate (an image's is the
    fixed ``IMAGE_TOKEN_ESTIMATE``) must fit ``context_length −
    (max_output_tokens + upstream.CLAMP_MARGIN_TOKENS)`` — the reservation
    the send gate makes (422 naming the numbers); a decompression bomb is
    413; anything else 415 whose message names what the bytes were recognised
    as (HEIC/HEIF, PDF, an Office package, a ZIP, UTF-16 —
    ``attachments.UnsupportedType``) and the way out. An empty file is 422.

    The file is durable on disk (temp + fsync + rename, server-named under
    ``attachments/{uid segment}/``) before its row is inserted; an insert
    failure removes the file. 201 → ``{id, kind, filename (client's, display
    only, control characters stripped), mime, size (stored bytes),
    token_estimate, context_length}``. The row stays unlinked
    (``message_id IS NULL``) until a send claims it; the 24h janitor removes
    uploads that never are.
    """
    settings = request.app.state.settings
    # M8.7/M8.8: the caps in force — the admin's override or the env default,
    # clamped to what the container's memory allows — read per upload.
    caps = await limits.in_force(db, settings)
    cap_mb: int = caps["max_upload_mb"]
    max_pages: int = caps["pdf_max_pages"]
    cap = cap_mb * 1024 * 1024
    async with _upload_slot(request, identity.uid), _upload_gate(request):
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
    if not data:
        raise HTTPException(status_code=422, detail="file is empty")

    cursor = await db.execute(
        "SELECT context_length, max_output_tokens, vision FROM model_settings"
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
            request, db, identity.uid, upload, sniffed.data, model_row, max_pages
        )
    if isinstance(sniffed, attachments.Processed):
        processed = sniffed
    else:
        if not model_row["vision"]:
            sniffed.close()
            raise HTTPException(status_code=422, detail="This model can't see images")
        async with _decode_gate(request, identity.uid):
            try:
                processed = await asyncio.get_running_loop().run_in_executor(
                    _TRANSCODE_POOL,
                    functools.partial(
                        attachments.decode_image, sniffed, max_dim=settings.max_image_dim
                    ),
                )
            except attachments.UnsupportedType as exc:
                raise HTTPException(status_code=415, detail=str(exc)) from None

    # The send gate's reservation (M5.2: the one cap plus the clamp margin).
    reserved = model_row["max_output_tokens"] + upstream.CLAMP_MARGIN_TOKENS
    budget = model_row["context_length"] - reserved
    if processed.token_estimate > budget:
        raise HTTPException(
            status_code=422,
            detail=(
                f"This file is about {processed.token_estimate} tokens, but this model"
                f" has room for {budget}: its {model_row['context_length']}-token"
                f" context minus the {reserved} tokens reserved for the reply."
            ),
        )

    attachment_id = uuid4().hex
    stored_path = attachments.new_stored_path(identity.uid, attachment_id, processed.extension)
    filename = attachments.sanitize_filename(upload.filename)
    await asyncio.to_thread(attachments.write_file, settings.data_dir, stored_path, processed.data)
    try:
        await db.execute(
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, token_estimate, created_at)"
            " VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                attachment_id,
                identity.uid,
                processed.kind,
                filename,
                processed.mime,
                len(processed.data),
                stored_path,
                processed.token_estimate,
                attachments.now_iso(),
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
        identity.uid,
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
        "token_estimate": processed.token_estimate,
        "context_length": model_row["context_length"],
    }


def _render_gate(request: Request) -> asyncio.Semaphore:
    """``pdf.RENDER_CONCURRENCY`` renders in flight app-wide, lazily created
    under the running loop like the decode gates."""
    gate = getattr(request.app.state, "render_gate", None)
    if gate is None:
        gate = request.app.state.render_gate = asyncio.Semaphore(pdf.RENDER_CONCURRENCY)
    return gate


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
    upload: UploadFile,
    data: bytes,
    model_row: aiosqlite.Row,
    max_pages: int,
) -> dict[str, Any]:
    """M8.6: a PDF for a vision model. Rendered by ``pdf.render_pages`` (a
    limited child process, under the per-user decode gate AND an app-wide
    ``RENDER_CONCURRENCY`` gate) into one image per page at ``max_image_dim``
    — PNG for a light page, JPEG for a heavy one; the page count is bounded
    by ``max_pages`` (the admin-adjustable cap, 413) and the token gate
    charges ``IMAGE_TOKEN_ESTIMATE`` per page
    (422 with the numbers). Stored as one ``document`` row — the original
    bytes, for download, never sent — plus one ``image`` row per page with
    ``source_id``/``page``, all files durable before any row is inserted,
    all removed if the insert fails. 201 → the document's upload shape plus
    ``pages: [{id, page}]``; a send names the document id alone and the
    server links its pages with it. Refused before anything is stored:
    a non-vision model (422), a password (415), an unrenderable file (415)."""
    settings = request.app.state.settings
    if not model_row["vision"]:
        raise HTTPException(
            status_code=422, detail="This model can't see images, so it can't read PDF pages"
        )
    async with _decode_gate(request, uid), _render_gate(request):
        try:
            pages = await pdf.render_pages(
                data, max_dim=settings.max_image_dim, max_pages=max_pages
            )
        except pdf.PdfRefused as exc:
            raise _pdf_refusal(exc, max_pages) from None
    token_estimate = len(pages) * attachments.IMAGE_TOKEN_ESTIMATE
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
    filename = attachments.sanitize_filename(upload.filename)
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
                    attachments.IMAGE_TOKEN_ESTIMATE,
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
        "token_estimate": token_estimate,
        "context_length": model_row["context_length"],
        "pages": [{"id": page_id, "page": index} for page_id, _, _, index in page_rows],
    }


@router.get("/attachments/{attachment_id}")
async def get_attachment(
    attachment_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> FileResponse:
    """The stored bytes, owner only (404 otherwise — not-found and not-yours
    are the same answer). Images: their re-encoded mime, ``Content-Disposition:
    inline``. Text: ``text/plain; charset=utf-8``, ``attachment`` — never
    rendered by the browser. Filename via ``filename*=UTF-8''`` plus an ASCII
    fallback with CR/LF/quotes stripped. ``Cache-Control: private, no-store``
    (shared browsers)."""
    cursor = await db.execute(
        "SELECT * FROM attachments WHERE id = ? AND user_uid = ?",
        (attachment_id, identity.uid),
    )
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="attachment not found")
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
    return FileResponse(path, media_type=row["mime"], headers=headers)
