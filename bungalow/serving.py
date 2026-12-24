"""Stored files as HTTP responses: a plain file through ``FileResponse``, a
sealed one decrypted chunk by chunk off the event loop. A sealed response
serves one byte range as 206 (a multi-range or ``If-Range`` request gets the
whole file), sends no ETag or Last-Modified, holds only the file's own key,
and stops when the browser that asked locks the project."""

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from bungalow import blobcrypt, filestore, keyring

PIECE = blobcrypt.CHUNK
log = logging.getLogger(__name__)


class _SealedStream(StreamingResponse):
    """Reads its first piece before it answers, so a file or a key gone since
    the route looked is a refusal and not an empty 200."""

    async def __call__(self, scope, receive, send) -> None:
        pieces = aiter(self.body_iterator)
        try:
            first = await anext(pieces, b"")  # ProjectLocked here is the app's own 423
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="file not found") from None

        async def whole() -> AsyncIterator[Any]:
            yield first
            async for piece in pieces:
                yield piece

        self.body_iterator = whole()
        try:
            await super().__call__(scope, receive, send)
        except keyring.ProjectLocked:
            log.info("download ended: project locked")


def _range(request: Request, size: int) -> tuple[int, int] | None | bool:
    """``(start, end)`` for one satisfiable range, None for the whole file,
    False for an unsatisfiable one."""
    header = request.headers.get("range")
    if not header or request.headers.get("if-range") or not header.startswith("bytes="):
        return None
    spec = header[len("bytes=") :].strip()
    if "," in spec:
        return None
    first, dash, last = spec.partition("-")
    if not dash:
        return None
    try:
        if first == "":
            count = int(last)
            if count <= 0 or size == 0:
                return False
            return max(0, size - count), size
        start = int(first)
        end = size if last == "" else min(int(last) + 1, size)
    except ValueError:
        return None
    if start < 0 or start >= size or end <= start:
        return False
    return start, end


def file_response(
    request: Request,
    path: Path,
    project_id: str | None,
    *,
    media_type: str,
    headers: Mapping[str, str],
) -> Response:
    """``path`` served for an entry of ``project_id`` (sealed exactly when
    that project is encrypted)."""
    sealed = filestore.sealing(project_id)
    if sealed is None:
        blobcrypt.open_file(path, None).close()
        return FileResponse(path, media_type=media_type, headers=dict(headers))
    size = blobcrypt.file_size(path, sealed)
    file_key = blobcrypt.key_of(path, sealed)
    alive = keyring.still_unlocked(sealed)
    out = {**headers, "Accept-Ranges": "bytes"}
    chosen = _range(request, size)
    if chosen is False:
        return Response(status_code=416, headers={**out, "Content-Range": f"bytes */{size}"})
    start, end = chosen if isinstance(chosen, tuple) else (0, size)
    status = 206 if isinstance(chosen, tuple) else 200
    if status == 206:
        out["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
    out["Content-Length"] = str(end - start)

    async def body() -> AsyncIterator[bytes]:
        handle = await asyncio.to_thread(blobcrypt.open_file, path, sealed, file_key=file_key)
        try:
            await asyncio.to_thread(handle.seek, start)
            left = end - start
            while left > 0:
                if not alive():
                    raise keyring.ProjectLocked(sealed)
                data = await asyncio.to_thread(handle.read, min(PIECE, left))
                if not data:
                    raise blobcrypt.crypto.CryptoError("sealed file ended early")
                left -= len(data)
                yield data
        finally:
            await asyncio.to_thread(handle.close)

    return _SealedStream(body(), status_code=status, media_type=media_type, headers=out)


async def in_threads(chunks: Iterator[bytes]) -> AsyncIterator[bytes]:
    """A blocking iterator's items, each fetched by ``asyncio.to_thread`` (which
    carries the request's keys, unlike Starlette's own thread pool)."""
    done = object()
    while (item := await asyncio.to_thread(next, chunks, done)) is not done:
        yield item  # type: ignore[misc]
