"""M2 attachment store: the sniffing/transcoding matrix, caps, model gating,
serving, isolation, the orphan janitor, the CSRF multipart scope, and the
metadata-only logging rule — all through the HTTP surface, plus unit tests
for the pure helpers in ``bungalow.attachments``. M3's audit fix set adds
the resource bounds (the 25 MP cap, the decode-only pool with per-user
fairness, the compose memory limit), the quiet client-abort 400, the second
CSRF gate, the info-string attachment label, and AVIF.

Nothing here touches the send route: linking uploads to messages and the
upstream history shape are the send integration's suite.
"""

import asyncio
import base64
import contextlib
import io
import logging
import math
import random
import re
import sqlite3
import struct
import threading
import time
import urllib.parse
import zipfile
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from conftest import (
    UPLOAD_HEADERS,
    as_admin,
    as_user,
    exif_rotated_jpeg,
    image_bytes,
    jpeg_bytes,
    make_settings,
    png_bytes,
    seed_model,
)
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from PIL import Image, PngImagePlugin, features

from bungalow import attachments, filestore, gates
from bungalow.db import connect, db_path, run_migrations
from bungalow.main import create_app

FIELDS = {"endpoint_id": "ep-1", "model": "test-model"}


# --- helpers -----------------------------------------------------------------


async def upload(
    client: httpx.AsyncClient,
    data: bytes,
    *,
    filename: str = "file.bin",
    content_type: str = "application/octet-stream",
    uid: str = "alice",
    fields: dict[str, str] = FIELDS,
    headers: dict[str, str] | None = None,
    upload_header: bool = True,
) -> httpx.Response:
    gate = UPLOAD_HEADERS if upload_header else {}
    return await client.post(
        "/api/attachments",
        files={"file": (filename, data, content_type)},
        data=dict(fields),
        headers={**gate, **as_user(uid), **(headers or {})},
    )


def raw_multipart(
    fields: dict[str, str], file: tuple[bytes, bytes] | None, boundary: str = "XbOuNdArY"
) -> tuple[bytes, str]:
    """Hand-built body: lets the filename carry bytes httpx's HTML5-style
    encoder would percent-escape (an escaped quote, raw control characters)
    and lets the file part be omitted entirely."""
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        for k, v in fields.items()
    ]
    if file is not None:
        raw_name, data = file
        parts.append(
            b"--"
            + boundary.encode()
            + b'\r\nContent-Disposition: form-data; name="file"; filename="'
            + raw_name
            + b'"\r\nContent-Type: application/octet-stream\r\n\r\n'
            + data
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def bomb_png(width: int, height: int, payload_rows: int = 1) -> bytes:
    """A well-formed PNG whose IHDR declares ``width x height`` but carries
    ``payload_rows`` rows of pixels: tiny on the wire, enormous when decoded."""

    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)  # 8-bit grayscale
    idat = zlib.compress(b"\x00" * ((1 + width) * payload_rows))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def noisy_png(size: tuple[int, int] = (64, 64)) -> bytes:
    """Incompressible pixels, so truncating the bytes lands inside IDAT."""
    rng = random.Random(7)
    raw = bytes(rng.getrandbits(8) for _ in range(size[0] * size[1] * 3))
    buffer = io.BytesIO()
    Image.frombytes("RGB", size, raw).save(buffer, format="PNG")
    return buffer.getvalue()


def decode(response: httpx.Response) -> Image.Image:
    return Image.open(io.BytesIO(response.content))


@contextlib.asynccontextmanager
async def app_with(
    tmp_path: Path, fake_openai: FakeOpenAI, **overrides: Any
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    """App + client on non-default settings (caps are per-app, frozen)."""
    application = create_app(
        make_settings(tmp_path / "data", **overrides), transport=fake_openai.transport
    )
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            yield application, c


async def fetch_row(app: FastAPI, attachment_id: str) -> dict[str, Any] | None:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,))
        row = await cursor.fetchone()
        return dict(row) if row is not None else None
    finally:
        await db.close()


def stored_files(app: FastAPI) -> list[Path]:
    root = attachments.attachments_root(app.state.settings.data_dir)
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


async def insert_attachment(
    data_dir: Path,
    *,
    uid: str = "alice",
    age_s: float,
    message_id: str | None = None,
) -> tuple[str, Path]:
    """A row + its file, dated ``age_s`` seconds ago — the janitor's fixtures."""
    attachment_id = uuid4().hex
    stored_path = attachments.new_stored_path(uid, attachment_id, "txt")
    path = attachments.write_file(data_dir, stored_path, b"payload")
    created = (datetime.now(UTC) - timedelta(seconds=age_s)).isoformat(timespec="microseconds")
    db = await connect(db_path(data_dir))
    try:
        await db.execute(
            "INSERT OR IGNORE INTO users (uid, username, is_seen_admin, last_seen)"
            " VALUES (?, ?, 0, ?)",
            (uid, uid, created),
        )
        await db.execute(
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, token_estimate, created_at) VALUES (?, ?, ?, 'text', 'f.txt',"
            " 'text/plain', 7, ?, 2, ?)",
            (attachment_id, message_id, uid, stored_path, created),
        )
        await db.commit()
    finally:
        await db.close()
    return attachment_id, path


async def insert_message(data_dir: Path, *, uid: str = "alice") -> str:
    """A conversation + one user message for ``uid`` (endpoint ep-1 must exist)."""
    now = datetime.now(UTC).isoformat()
    message_id = uuid4().hex
    db = await connect(db_path(data_dir))
    try:
        await db.execute(
            "INSERT OR IGNORE INTO users (uid, username, is_seen_admin, last_seen)"
            " VALUES (?, ?, 0, ?)",
            (uid, uid, now),
        )
        conversation_id = uuid4().hex
        await db.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
            " updated_at) VALUES (?, ?, 'ep-1', 'test-model', 't', ?, ?)",
            (conversation_id, uid, now, now),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at)"
            " VALUES (?, ?, 'user', 'hi', ?)",
            (message_id, conversation_id, now),
        )
        await db.commit()
    finally:
        await db.close()
    return message_id


async def wait_until(predicate: Any, timeout_s: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "condition not reached in time"
        await asyncio.sleep(0.01)


# --- pure helpers ------------------------------------------------------------


def test_uid_segment_raw_when_safe_else_urlsafe_base64() -> None:
    assert attachments.uid_segment("alice") == "alice"
    assert attachments.uid_segment("a.b-c_9") == "a.b-c_9"
    for uid in ("user@example.com", "a/b", "a b", ".", "..", "ünïcode", "x\\y"):
        segment = attachments.uid_segment(uid)
        assert segment != uid
        assert re.fullmatch(r"[A-Za-z0-9_-]+", segment), uid  # one path component, no dots
        assert segment == base64.urlsafe_b64encode(uid.encode()).decode().rstrip("=")


def test_estimate_tokens_is_ceil_of_chars_over_four() -> None:
    assert [attachments.estimate_tokens("x" * n) for n in (0, 1, 4, 5, 8, 9)] == [0, 1, 1, 2, 2, 3]


def test_inline_text_block_fence_outgrows_the_content() -> None:
    assert (
        attachments.inline_text_block("notes.txt", "hello")
        == '\n\n```text name="notes.txt"\nhello\n```'
    )
    nested = attachments.inline_text_block("README.md", "```py\nprint(1)\n```")
    assert nested.startswith('\n\n````text name="README.md"\n')
    assert nested.endswith("\n```py\nprint(1)\n```\n````")
    assert "\n```````text" in attachments.inline_text_block("x", "a `````` b")  # 6 → 7
    # A filename cannot break out of the info string: controls are stripped
    # (sanitize_filename), and quotes/backticks — the two characters that
    # would end the name or void the fence — are dropped.
    assert 'name="badname.txt"' in attachments.inline_text_block("bad\r\nname.txt", "x")
    assert 'name="say hi.txt"' in attachments.inline_text_block('say "hi".txt', "x")
    assert 'name="tick.txt"' in attachments.inline_text_block("ti`ck.txt", "x")
    assert 'name="file"' in attachments.inline_text_block('"', "x")


def fence_walk(markdown: str) -> tuple[list[bool], bool]:
    """CommonMark's backtick-fence rule, reduced: returns which lines sit
    inside a fenced block, and whether a fence is still open at the end. An
    opener may carry an info string; a closer must be at least as long as
    its opener and carry nothing else."""
    inside: list[bool] = []
    open_len = 0
    for line in markdown.split("\n"):
        match = re.match(r"^(`{3,})(.*)$", line)
        if open_len and match and len(match.group(1)) >= open_len and not match.group(2).strip():
            open_len = 0
            inside.append(True)
        elif not open_len and match and "`" not in match.group(2):
            open_len = len(match.group(1))
            inside.append(True)
        else:
            inside.append(bool(open_len))
    return inside, bool(open_len)


def test_inline_text_block_survives_a_bracket_in_the_name_and_an_open_user_fence() -> None:
    """Audit (M2 review, lower-severity): the old ``[Attached file: …]`` line
    was truncated by a ``]`` in the filename, and an unterminated fence in
    the user's own text swallowed the label and un-fenced the file body.
    With the name in the info string the ``]`` is inert, and the block's
    fence is sized against the PRECEDING text too, so the user's open fence
    is closed by the block's closer and the file text ends inside a fence
    the model sees closed."""
    block = attachments.inline_text_block("we]ird [1].txt", "payload")
    assert block == '\n\n```text name="we]ird [1].txt"\npayload\n```'

    for user_text in ("look:\n```\nnot closed", "deep:\n`````\nstill open"):
        message = user_text + attachments.inline_text_block(
            "notes.txt", "FILE-LINE-1\nFILE-LINE-2", preceding=user_text
        )
        inside, still_open = fence_walk(message)
        lines = message.split("\n")
        assert not still_open, message
        assert all(inside[i] for i, line in enumerate(lines) if line.startswith("FILE-LINE")), (
            message
        )
        # Control: the same file block sized without the preceding text is
        # the case this pins — the user's 5-tick fence stays
        # open around the file.
    unaware = "deep:\n`````\nstill open" + attachments.inline_text_block("n.txt", "FILE-LINE-1")
    assert fence_walk(unaware)[1] is True


def test_sanitize_filename_strips_controls_keeps_the_rest() -> None:
    assert attachments.sanitize_filename('we"ird\r\n\tname é.txt') == 'we"irdname é.txt'
    assert attachments.sanitize_filename("bidi\u202e.txt") == "bidi.txt"
    # The implicit marks (LRM, RLM, ALM) reorder a display just as the
    # embedding controls do — audit (M2 review): they used to pass.
    assert attachments.sanitize_filename("gpj\u200e.exe\u200f\u061c") == "gpj.exe"
    assert attachments.sanitize_filename("ctl\x01\x7f\x85.txt") == "ctl.txt"
    assert attachments.sanitize_filename("../../x") == "../../x"  # display only
    assert attachments.sanitize_filename(None) == "file"
    assert attachments.sanitize_filename("\x01\x02") == "file"
    assert len(attachments.sanitize_filename("a" * 300)) == attachments.FILENAME_MAX_CHARS


def test_content_disposition_is_header_safe_with_utf8_star() -> None:
    value = attachments.content_disposition("attachment", 'we"ird\r\nname é.txt')
    assert value == (
        "attachment; filename=\"weirdname .txt\"; filename*=UTF-8''weirdname%20%C3%A9.txt"
    )
    assert attachments.content_disposition("inline", "✓").startswith('inline; filename="file"')


def test_stored_file_stays_under_the_attachments_root(tmp_path: Path) -> None:
    good = attachments.stored_file(tmp_path, "attachments/alice/abc.png")
    assert good == (tmp_path / "attachments" / "alice" / "abc.png").resolve()
    for bad in (
        "attachments/../bungalow.db",
        "../x",
        "/etc/passwd",
        "attachments",
        "attachments/",
        "attachments/alice/../../x",
    ):
        with pytest.raises(ValueError):
            attachments.stored_file(tmp_path, bad)


def test_rows_out_shape() -> None:
    rows = [
        {
            "id": "a",
            "kind": "text",
            "filename": "f.txt",
            "mime": "text/plain",
            "size": 3,
            "stored_path": "attachments/u/a.txt",
            "token_estimate": 1,
            "message_id": None,
        }
    ]
    assert attachments.rows_out(rows) == [
        {
            "id": "a",
            "kind": "text",
            "filename": "f.txt",
            "mime": "text/plain",
            "size": 3,
            "source_id": None,
            "page": None,
            "project": None,
        }
    ]


async def test_read_helpers(tmp_path: Path) -> None:
    image = tmp_path / "a.png"
    image.write_bytes(b"\x89PNG")
    expected = "data:image/png;base64," + base64.b64encode(b"\x89PNG").decode()
    assert await attachments.read_data_url(image, "image/png") == expected
    text = tmp_path / "a.txt"
    text.write_bytes("﻿hi".encode())
    assert await attachments.read_text(text) == "hi"


def test_delete_files_is_best_effort_and_counts(tmp_path: Path) -> None:
    present = attachments.write_file(tmp_path, "attachments/u/one.txt", b"1")
    removed = attachments.delete_files(
        tmp_path, ["attachments/u/one.txt", "attachments/u/missing.txt", "../escape"]
    )
    assert removed == 1 and not present.exists()
    assert (tmp_path / "escape").exists() is False


def test_sniff_text_and_binary_directly() -> None:
    text = attachments.sniff_and_process(b"hello", max_dim=2048)
    assert (text.kind, text.mime, text.extension, text.token_estimate) == (
        "text",
        "text/plain",
        "txt",
        2,
    )
    with pytest.raises(attachments.UnsupportedType, match="UTF-16"):
        attachments.sniff_and_process("hello".encode("utf-16-le"), max_dim=2048)  # NULs
    with pytest.raises(attachments.ImageTooLarge):
        attachments.sniff_and_process(bomb_png(30000, 30000), max_dim=2048)


# --- migration ---------------------------------------------------------------


async def test_migration_004_attachments_schema(tmp_path: Path) -> None:
    db_file = tmp_path / "t.db"
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert int((await cursor.fetchone())[0]) >= 4  # 004 applied; the exact pin is M3's
        cursor = await db.execute("PRAGMA table_info(attachments)")
        assert {row["name"] for row in await cursor.fetchall()} == {
            "id",
            "message_id",
            "user_uid",
            "kind",
            "filename",
            "mime",
            "size",
            "stored_path",
            "token_estimate",
            "created_at",
            "source_id",  # 011 rebuilds the table with the two PDF-page columns
            "page",
            "version_id",  # 016 rebuilds it again: a row may reference a file version
            "copy_dim",  # 017: the size a version row's picture copy was made at
            "origin",  # 019: NULL for the person's own rows, 'tool' for a tool's pictures
            "sealed_for",  # 030: the encrypted project its files and name are sealed for
        }
        cursor = await db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'attachments'"
        )
        # idx_attachments_orphans, created here, is dropped again by 005 (the
        # janitor never used it); its absence is pinned in test_conversations.
        assert "idx_attachments_message" in {row["name"] for row in await cursor.fetchall()}
        now = datetime.now(UTC).isoformat()
        await db.execute(
            "INSERT INTO users (uid, username, is_seen_admin, last_seen) VALUES ('u', 'u', 0, ?)",
            (now,),
        )
        base = (
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, token_estimate, created_at) VALUES (?, ?, ?, ?, 'f', 'text/plain',"
            " 1, 'attachments/u/x.txt', NULL, ?)"
        )
        with pytest.raises(sqlite3.IntegrityError):  # kind is constrained
            await db.execute(base, ("a1", None, "u", "video", now))
        with pytest.raises(sqlite3.IntegrityError):  # owner must exist
            await db.execute(base, ("a2", None, "ghost", "text", now))
        # ON DELETE SET NULL: the row survives its message.
        await db.execute(
            "INSERT INTO endpoints (id, name, base_url, created_at) VALUES ('e', 'n', 'u', ?)",
            (now,),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
            " updated_at) VALUES ('c', 'u', 'e', 'm', 't', ?, ?)",
            (now, now),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at)"
            " VALUES ('m', 'c', 'user', 'x', ?)",
            (now,),
        )
        await db.execute(base, ("a3", "m", "u", "image", now))
        await db.execute("DELETE FROM messages WHERE id = 'm'")
        cursor = await db.execute("SELECT message_id FROM attachments WHERE id = 'a3'")
        row = await cursor.fetchone()
        assert row is not None and row["message_id"] is None
    finally:
        await db.close()


# --- upload: the sniffing / transcoding matrix -------------------------------


async def test_png_stays_png(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app, vision=True)
    response = await upload(client, png_bytes((6, 5)), filename="pic.png", content_type="image/png")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["kind"] == "image" and body["mime"] == "image/png"
    # An image carries the fixed estimate, returned AND stored — the
    # send-time fit check reads the column.
    assert body["token_estimate"] == attachments.IMAGE_TOKEN_ESTIMATE == 1024
    assert body["context_length"] == 8192
    assert body["filename"] == "pic.png" and body["size"] > 0
    assert body["project"] is None  # a Simple upload owns its bytes
    row = await fetch_row(app, body["id"])
    assert row is not None and row["token_estimate"] == attachments.IMAGE_TOKEN_ESTIMATE
    got = await client.get(f"/api/attachments/{body['id']}", headers=as_user("alice"))
    assert got.status_code == 200
    assert len(got.content) == body["size"]
    image = decode(got)
    assert image.format == "PNG" and image.size == (6, 5)


async def test_jpeg_stays_jpeg(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app, vision=True)
    response = await upload(client, jpeg_bytes((6, 5)), filename="pic.jpg")
    assert response.status_code == 201
    body = response.json()
    assert body["mime"] == "image/jpeg"
    got = await client.get(f"/api/attachments/{body['id']}", headers=as_user("alice"))
    assert got.headers["content-type"] == "image/jpeg"
    image = decode(got)
    assert image.format == "JPEG" and image.size == (6, 5)
    row = await fetch_row(app, body["id"])
    assert row is not None and row["stored_path"].endswith(".jpg")


def mpo_bytes(size: tuple[int, int] = (6, 5)) -> bytes:
    """A two-frame JPEG (MPF APP2 segment) — what Pillow reports as MPO."""
    first = Image.new("RGB", size, (200, 30, 90))
    second = Image.new("RGB", size, (30, 90, 200))
    buffer = io.BytesIO()
    first.save(buffer, format="MPO", save_all=True, append_images=[second])
    return buffer.getvalue()


async def test_multi_frame_jpeg_stays_jpeg(app: FastAPI, client: httpx.AsyncClient) -> None:
    """Camera bursts and stereo pairs are JPEGs with more than one frame, and
    Pillow calls them MPO. To the user (and every viewer) the file is a .jpg:
    it must not become a lossless PNG that every later turn inlines as
    base64. The plain-JPEG test above is the control."""
    await seed_model(app, vision=True)
    source = mpo_bytes((6, 5))
    assert Image.open(io.BytesIO(source)).format == "MPO" and source[:3] == b"\xff\xd8\xff"
    response = await upload(client, source, filename="burst.jpg")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["mime"] == "image/jpeg"
    row = await fetch_row(app, body["id"])
    assert row is not None and row["stored_path"].endswith(".jpg")
    got = await client.get(f"/api/attachments/{body['id']}", headers=as_user("alice"))
    image = decode(got)
    assert image.format == "JPEG" and image.size == (6, 5)
    assert getattr(image, "n_frames", 1) == 1  # first frame only


@pytest.mark.parametrize("fmt", ["WEBP", "GIF", "BMP", "TIFF", "AVIF"])
async def test_other_image_formats_become_png(
    app: FastAPI, client: httpx.AsyncClient, fmt: str
) -> None:
    await seed_model(app, vision=True)
    response = await upload(client, image_bytes(fmt, (5, 3)), filename=f"pic.{fmt.lower()}")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["kind"] == "image" and body["mime"] == "image/png"
    got = await client.get(f"/api/attachments/{body['id']}", headers=as_user("alice"))
    image = decode(got)
    assert image.format == "PNG" and image.size == (5, 3)


async def test_avif_is_decoded_by_the_shipped_pillow() -> None:
    """AVIF is decodable by the shipped Pillow but was not always
    allowlisted, so it used to fall through to a bare 415. The decision is
    environment-bound — the Pillow wheel bundles libavif — so the feature is
    asserted, not skipped: a build without it must revisit the allowlist
    (the contract's other branch is the HEIF-style convert-first hint)."""
    assert features.check("avif"), "the shipped Pillow lost AVIF: re-decide the allowlist"
    data = image_bytes("AVIF", (6, 5))
    assert data[4:12] == b"ftypavif"
    processed = attachments.sniff_and_process(data, max_dim=2048)
    assert (processed.kind, processed.mime) == ("image", "image/png")
    assert Image.open(io.BytesIO(processed.data)).size == (6, 5)


async def test_extension_and_content_type_are_ignored(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app, vision=True)
    lying_text = await upload(client, png_bytes(), filename="notes.txt", content_type="text/plain")
    assert lying_text.status_code == 201
    assert (lying_text.json()["kind"], lying_text.json()["mime"]) == ("image", "image/png")
    lying_image = await upload(
        client, b"just text\n", filename="photo.png", content_type="image/png"
    )
    assert lying_image.status_code == 201
    assert (lying_image.json()["kind"], lying_image.json()["mime"]) == ("text", "text/plain")


async def test_truncated_image_is_415(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app, vision=True)
    full = noisy_png()
    assert (await upload(client, full)).status_code == 201  # control
    response = await upload(client, full[: len(full) // 2], filename="cut.png")
    assert response.status_code == 415
    assert "decoded" in response.json()["detail"]


async def test_random_binary_is_415(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app, vision=True)
    # No NUL (so the UTF-8 decode is what refuses it) and none of the typed
    # 415's markers: the generic message is the one under test.
    response = await upload(client, bytes(range(1, 256)) * 4, filename="blob.bin")
    assert response.status_code == 415
    assert response.json()["detail"] == "not an image or UTF-8 text file"
    assert stored_files(app) == []


# A text-encoded PostScript program. With every Pillow plugin in play this
# opens as EPS and load() shells out to Ghostscript (no timeout); under the
# IMAGE_FORMATS allowlist it is what its bytes are — ASCII text.
EPS = b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 100 100\n0 0 100 100 rectfill\nshowpage\n"
# Text-encoded image formats Pillow would otherwise open as images.
TEXT_IMAGES = {
    "xpm": b'/* XPM */\nstatic char *x[] = {\n"2 2 1 1",\n"a c #000000",\n"aa",\n"aa"\n};\n',
    "xbm": b"#define x_width 8\n#define x_height 1\nstatic char x_bits[] = {0xff};\n",
    "pbm": b"P1\n2 2\n0 1\n1 0\n",
}


def test_eps_never_reaches_the_postscript_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pinned independently of whether ``gs`` is installed: the EPS plugin's
    factory is spied on, and sniffing must not consult it at all — the
    allowlist, not a missing binary, is what keeps PostScript out."""
    consulted: list[str] = []
    factory, accept = Image.OPEN["EPS"]

    def spy(fp: Any, filename: Any) -> Any:
        consulted.append("EPS")
        return factory(fp, filename)

    monkeypatch.setitem(Image.OPEN, "EPS", (spy, accept))
    assert Image.open(io.BytesIO(EPS)).format == "EPS"  # control: the spy is wired
    assert consulted == ["EPS"]
    consulted.clear()

    processed = attachments.sniff_and_process(EPS, max_dim=2048)
    assert consulted == []
    assert (processed.kind, processed.mime) == ("text", "text/plain")
    # The allowlist still admits every format the contract names.
    webp = attachments.sniff_and_process(image_bytes("WEBP", (5, 3)), max_dim=2048)
    assert (webp.kind, webp.mime) == ("image", "image/png")
    assert set(attachments.IMAGE_FORMATS) == {
        "PNG",
        "JPEG",
        "GIF",
        "WEBP",
        "BMP",
        "TIFF",
        "AVIF",
    }


@pytest.mark.parametrize("name", sorted(TEXT_IMAGES))
async def test_text_encoded_image_formats_are_stored_as_text(
    app: FastAPI, client: httpx.AsyncClient, name: str
) -> None:
    """XPM/XBM are C source and ASCII PBM is text: a .c/.h/.txt the user
    attaches must reach the model as its characters, not as re-encoded
    pixels — and a non-vision model must not refuse it as an image."""
    await seed_model(app, vision=False)
    data = TEXT_IMAGES[name]
    # Control: Pillow takes it for an image. Its newer versions no longer do
    # for this XBM, and what the app stores must not depend on that.
    if name != "xbm":
        assert Image.open(io.BytesIO(data)).format is not None
    response = await upload(client, data, filename=f"icon.{name}")
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["kind"], body["mime"]) == ("text", "text/plain")
    got = await client.get(f"/api/attachments/{body['id']}", headers=as_user("alice"))
    assert got.content == data


@pytest.mark.parametrize(
    ("filename", "text"),
    [
        ("notes.txt", "hello world\n"),
        ("script.py", "def f(x):\n    return x * 2\n"),
        ("data.csv", "a,b,c\n1,2,3\n4,5,6\n"),
    ],
)
async def test_utf8_text_is_stored_with_an_estimate(
    app: FastAPI, client: httpx.AsyncClient, filename: str, text: str
) -> None:
    await seed_model(app)  # no vision flag needed for text
    data = text.encode()
    response = await upload(client, data, filename=filename)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["kind"] == "text" and body["mime"] == "text/plain"
    assert body["size"] == len(data) and body["filename"] == filename
    assert body["token_estimate"] == -(-len(text) // 4) and body["context_length"] == 8192
    got = await client.get(f"/api/attachments/{body['id']}", headers=as_user("alice"))
    assert got.status_code == 200 and got.content == data
    assert got.headers["content-type"] == "text/plain; charset=utf-8"
    assert got.headers["content-disposition"].startswith("attachment; ")


async def test_invalid_utf8_is_415(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    response = await upload(client, b"caf\xe9 au lait", filename="latin1.txt")
    assert response.status_code == 415
    # Latin-1 is not UTF-16 (no NUL interleave, no BOM): the generic message.
    assert response.json()["detail"] == "not an image or UTF-8 text file"


async def test_utf16_text_is_415_not_mangled(app: FastAPI, client: httpx.AsyncClient) -> None:
    # Every NUL is a valid UTF-8 code point, so a UTF-16 file would decode
    # "successfully" into interleaved garbage without the NUL rule.
    await seed_model(app)
    response = await upload(client, "hello".encode("utf-16-le"), filename="u16.txt")
    assert response.status_code == 415
    assert response.json()["detail"] == (
        "this text file is UTF-16 — save it as UTF-8 and attach again"
    )


async def test_empty_file_is_422(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    response = await upload(client, b"", filename="empty.txt")
    assert response.status_code == 422
    assert response.json()["detail"] == "file is empty"


async def test_heic_gets_a_convert_hint(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app, vision=True)
    heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 64
    response = await upload(client, heic, filename="IMG_0001.HEIC", content_type="image/heic")
    assert response.status_code == 415
    detail = response.json()["detail"]
    assert "HEIC" in detail and "JPEG" in detail and "PNG" in detail
    # M4's typed 415s leave the M2 wording alone.
    assert detail == "HEIC/HEIF images can't be decoded here — convert to JPEG or PNG first"


# --- typed 415s ---------------------------------------------------------
# The generic "unsupported file type" split by what the bytes are recognised
# as, each message naming the type and the way out. Byte checks only: a
# prefix, the entry paths a ZIP stores uncompressed, a BOM or the NUL
# interleave of UTF-16 — no decoder or parser runs on the refused bytes.


def zip_bytes(*names: str) -> bytes:
    """A real ZIP (stdlib) holding one small XML entry per name. The Office
    formats are ZIP packages told apart by their entry paths."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in names:
            archive.writestr(name, '<?xml version="1.0"?><root/>')
    return buffer.getvalue()


# Header, then the binary comment line producers emit so transfer tools treat
# the file as binary, then a stream with raw bytes — the shape of a real PDF.
PDF = (
    b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
    b"stream\n\x00\x01\x02\xff\nendstream\n%%EOF\n"
)
# Non-Latin text: no NUL interleave, so the BOM alone has to identify it.
CJK = "\u4f60\u597d, \u4e16\u754c \u2014 hello\n"
TYPED_415S = {
    "docx": (
        zip_bytes("[Content_Types].xml", "word/document.xml"),
        "Word documents aren't supported — save as .txt or .md, or paste the text",
    ),
    "xlsx": (
        zip_bytes("[Content_Types].xml", "xl/workbook.xml"),
        "Excel workbooks aren't supported — export a sheet as CSV",
    ),
    "pptx": (
        zip_bytes("[Content_Types].xml", "ppt/slides/slide1.xml"),
        "PowerPoint files aren't supported — paste the text",
    ),
    "zip": (
        zip_bytes("notes.txt", "photos/holiday.jpg"),
        "ZIP archives aren't supported — attach the files inside",
    ),
    "utf16-le-bom": (
        b"\xff\xfe" + CJK.encode("utf-16-le"),
        "this text file is UTF-16 — save it as UTF-8 and attach again",
    ),
    "utf16-be-bom": (
        b"\xfe\xff" + CJK.encode("utf-16-be"),
        "this text file is UTF-16 — save it as UTF-8 and attach again",
    ),
    "utf16-le-no-bom": (
        "Grüße, Welt: hello world\n".encode("utf-16-le"),
        "this text file is UTF-16 — save it as UTF-8 and attach again",
    ),
    "utf16-be-no-bom": (
        "hello world\n".encode("utf-16-be"),
        "this text file is UTF-16 — save it as UTF-8 and attach again",
    ),
    "binary": (bytes(range(1, 256)) * 4, "not an image or UTF-8 text file"),
}


@pytest.mark.parametrize("name", list(TYPED_415S))
async def test_typed_415_names_the_type_and_the_way_out(
    app: FastAPI, client: httpx.AsyncClient, name: str
) -> None:
    await seed_model(app, vision=True)
    data, expected = TYPED_415S[name]
    if name.startswith(("docx", "xlsx", "pptx", "zip")):
        assert data.startswith(b"PK\x03\x04")  # control: a real local-file header
    if name in ("utf16-le-bom", "utf16-be-bom"):
        assert not all(byte == 0 for byte in data[3::2])  # control: the BOM is load-bearing
    response = await upload(client, data, filename=f"upload.{name}")
    assert response.status_code == 415, response.text
    assert response.json()["detail"] == expected
    assert stored_files(app) == []


def test_typed_415_matrix_directly() -> None:
    for name, (data, expected) in TYPED_415S.items():
        with pytest.raises(attachments.UnsupportedType) as excinfo:
            attachments.sniff(data)
        assert str(excinfo.value) == expected, name


async def test_image_bytes_win_over_the_pdf_and_office_markers(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Order preserved: Pillow's identification runs before any marker check,
    so an image whose metadata carries "word/" or "%PDF-" is still an image."""
    await seed_model(app, vision=True)
    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "exported from word/document.xml, was %PDF-1.7")
    data = image_bytes("PNG", (4, 4), pnginfo=info)
    assert b"word/" in data and b"%PDF-" in data  # control
    response = await upload(client, data, filename="scan.png")
    assert response.status_code == 201, response.text
    assert response.json()["kind"] == "image"


async def test_markers_inside_utf8_text_leave_it_text(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """The typed messages refine the REFUSAL; the accepted set — valid UTF-8
    without a NUL — is unchanged except for one header: "%PDF-" away from the
    start is just text, but a file that STARTS with it is a PDF even when every
    byte is ASCII (a hand-written minimal PDF) — inlining page-description code
    as text would not help anyone, so the header is checked before UTF-8."""
    await seed_model(app)
    mention = b"The header line of a PDF reads %PDF-1.7; a DOCX is a ZIP with word/document.xml.\n"
    response = await upload(client, mention, filename="notes.md")
    assert response.status_code == 201, response.text
    assert response.json()["kind"] == "text"
    ascii_pdf = (
        b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
    )
    response = await upload(client, ascii_pdf, filename="minimal.pdf")
    # M8.6: a PDF renders instead (test_pdf.py); on this vision-less model
    # that is the 422 below, and never a 201 text row.
    assert response.status_code == 422, response.text
    assert "PDF" in response.json()["detail"]


async def test_over_cap_is_413_even_with_a_lying_content_length(
    tmp_path: Path, fake_openai: FakeOpenAI
) -> None:
    async with app_with(tmp_path, fake_openai, max_upload_mb=1) as (app, client):
        await seed_model(app, context_length=10_000_000)  # the budget check must not mask 413
        cap = 1024 * 1024
        over = b"a" * (cap + 1)
        lying = await upload(client, over, headers={"Content-Length": "512"})
        assert lying.status_code == 413
        assert "1 MB" in lying.json()["detail"]
        honest = await upload(client, over)
        assert honest.status_code == 413
        assert stored_files(app) == []
        exact = await upload(client, b"a" * cap)  # control: the cap itself fits
        assert exact.status_code == 201
        assert len(stored_files(app)) == 1


async def test_decompression_bomb_is_413(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app, vision=True)
    assert (await upload(client, bomb_png(4, 1), filename="tiny.png")).status_code == 201  # control
    huge = await upload(client, bomb_png(30000, 30000), filename="bomb.png")  # 900 MP
    assert huge.status_code == 413
    assert "pixels" in huge.json()["detail"]
    # The cap is 25 MP — a near-cap WebP MEASURED at ~3.9x
    # its raw buffer blew the old 50 MP envelope — and the 413 names it.
    assert attachments.MAX_IMAGE_PIXELS == 25_000_000
    assert "25 megapixels" in huge.json()["detail"]
    # Just over the threshold (5001 x 5001) — far under what Pillow's own
    # default tiering (warn past ~89 MP, error past twice that) would even
    # have warned about.
    side = math.isqrt(attachments.MAX_IMAGE_PIXELS) + 1
    edge = await upload(client, bomb_png(side, side), filename="bomb2.png")
    assert edge.status_code == 413
    # A 24 MP phone photo (6000 x 4000) still declares under the cap.
    assert 6000 * 4000 <= attachments.MAX_IMAGE_PIXELS
    # Under it, a complete image of the same construction decodes normally:
    # the 413 is a threshold on the declared size, not a shape heuristic.
    under = await upload(client, bomb_png(2000, 2000, payload_rows=2000), filename="big.png")
    assert under.status_code == 201
    got = await client.get(f"/api/attachments/{under.json()['id']}", headers=as_user("alice"))
    assert decode(got).size == (2000, 2000)
    assert len(stored_files(app)) == 2


async def test_decodes_run_at_most_two_at_a_time(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Six image uploads by six users at once: the decode pool admits
    TRANSCODE_CONCURRENCY, the rest queue. On asyncio's default executor all
    six would run (min(32, ncpu + 4) threads), each up to hundreds of MB at
    the pixel cap. Six USERS, because the per-user gate (next test) would
    otherwise serialize one user's six on its own."""
    await seed_model(app, vision=True)
    lock = threading.Lock()
    active = 0
    peak = 0
    real = attachments.decode_image

    def slow(image: Image.Image, *, max_dim: int) -> attachments.Processed:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.1)
            return real(image, max_dim=max_dim)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(attachments, "decode_image", slow)
    responses = await asyncio.gather(
        *(upload(client, png_bytes(), filename=f"f{i}.png", uid=f"user{i}") for i in range(6))
    )
    assert [r.status_code for r in responses] == [201] * 6
    # == not <=: two DID overlap, so the bound (not serial luck) is what capped it.
    assert peak == gates.TRANSCODE_CONCURRENCY == 2


async def test_text_uploads_and_other_users_never_queue_behind_a_decode(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pool used to carry text sniffing too, so a 1 KB text
    upload waited behind every decode ahead of it (measured 0.02 s → 6.6 s).
    Now only decodes use the pool and each user holds at most one worker:
    with BOTH workers parked on alice's and carol's decodes, bob's text
    upload completes at once; alice's second image waits on her gate even
    once carol's worker is free, and runs when her first decode ends."""
    await seed_model(app, vision=True)
    lock = threading.Lock()
    entered: list[tuple[int, int]] = []
    release = {size: threading.Event() for size in ((3, 3), (4, 4), (5, 5))}
    release[(4, 4)].set()  # alice's second decode runs straight through once admitted
    real = attachments.decode_image

    def parked(image: Image.Image, *, max_dim: int) -> attachments.Processed:
        size = image.size
        with lock:
            entered.append(size)
        assert release[size].wait(timeout=10), "test left a decode parked"
        return real(image, max_dim=max_dim)

    monkeypatch.setattr(attachments, "decode_image", parked)
    try:
        alice_first = asyncio.create_task(upload(client, png_bytes((3, 3)), filename="a1.png"))
        carol = asyncio.create_task(
            upload(client, png_bytes((5, 5)), filename="c.png", uid="carol")
        )
        await wait_until(lambda: sorted(entered) == [(3, 3), (5, 5)])  # both workers held

        bob = await asyncio.wait_for(
            upload(client, b"one kilobyte of notes", filename="b.txt", uid="bob"), timeout=2
        )
        assert bob.status_code == 201  # never touched the pool

        alice_second = asyncio.create_task(upload(client, png_bytes((4, 4)), filename="a2.png"))
        release[(5, 5)].set()
        assert (await carol).status_code == 201
        await asyncio.sleep(0.2)  # a worker is free now...
        assert entered == [(3, 3), (5, 5)] or entered == [(5, 5), (3, 3)]  # ...but her gate holds

        release[(3, 3)].set()
        assert (await alice_first).status_code == 201
        assert (await alice_second).status_code == 201
        assert entered[-1] == (4, 4)
    finally:
        for event in release.values():
            event.set()


def disconnecting(app: FastAPI, *, after_bytes: int) -> Callable[..., Awaitable[None]]:
    """ASGI wrapper: the first ``receive`` delivers only ``after_bytes`` of
    the body with ``more_body``, the next says ``http.disconnect`` — exactly
    what a client abort looks like to Starlette, whose ``Request.stream()``
    then raises ``ClientDisconnect``. The underlying receive is not called a
    second time: httpx's ASGITransport would block it until the response."""

    async def wrapped(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        delivered = False

        async def receive_partial() -> Any:
            nonlocal delivered
            if delivered:
                return {"type": "http.disconnect"}
            message = await receive()
            delivered = True
            body = message["body"][:after_bytes]
            return {"type": "http.request", "body": body, "more_body": True}

        await app(scope, receive_partial, send)

    return wrapped


async def test_client_abort_mid_upload_is_a_quiet_400(
    app: FastAPI, caplog: pytest.LogCaptureFixture
) -> None:
    """An aborted upload body used to raise ``ClientDisconnect`` out of
    the hand-parsed route — a 500 plus an ERROR traceback for every user
    cancel. Now a 400 "upload aborted", INFO at most."""
    await seed_model(app)
    transport = httpx.ASGITransport(app=disconnecting(app, after_bytes=40))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as aborted:
        with caplog.at_level(logging.INFO):
            response = await upload(aborted, b"x" * 4096, filename="cut.txt")
    assert response.status_code == 400
    assert response.json() == {"detail": "upload aborted"}
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert stored_files(app) == []
    # Control: the same request through the plain transport is a 201, so the
    # disconnect (not the request) is what produced the 400.
    plain = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=plain, base_url="http://testserver") as whole:
        assert (await upload(whole, b"x" * 4096, filename="cut.txt")).status_code == 201


def test_compose_memory_limit_covers_two_decodes_at_the_cap() -> None:
    """The bound is enforced by the container, not by a
    comment — and it must keep covering the envelope the code defines:
    baseline + TRANSCODE_CONCURRENCY decodes at MAX_IMAGE_PIXELS x 4 bytes x
    the measured peak multiplier, plus the in-flight upload bodies."""
    compose = (Path(__file__).resolve().parent.parent / "compose.yml").read_text()
    match = re.search(r"^\s+mem_limit:\s*(\d+)([gm])\b", compose, re.MULTILINE)
    assert match, "compose.yml lost its mem_limit"
    limit = int(match.group(1)) * (1024**3 if match.group(2) == "g" else 1024**2)
    per_decode = attachments.MAX_IMAGE_PIXELS * 4 * attachments.DECODE_PEAK_MULTIPLIER
    baseline = 128 * 1024**2  # the idle app measured under 100 MB RSS
    uploads = gates.TRANSCODE_CONCURRENCY * 20 * 1024**2  # default upload cap
    envelope = baseline + gates.TRANSCODE_CONCURRENCY * per_decode + uploads
    assert limit >= envelope, (limit, envelope)


async def test_exif_orientation_is_applied_and_stripped(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app, vision=True)
    source = exif_rotated_jpeg((8, 4), orientation=6)
    original = Image.open(io.BytesIO(source))
    assert original.size == (8, 4) and original.getexif()[0x0112] == 6  # control
    response = await upload(client, source, filename="phone.jpg")
    assert response.status_code == 201
    got = await client.get(f"/api/attachments/{response.json()['id']}", headers=as_user("alice"))
    image = decode(got)
    assert image.format == "JPEG" and image.size == (4, 8)
    assert image.getexif().get(0x0112) is None


async def test_oversize_image_is_downscaled_to_max_dim(
    tmp_path: Path, fake_openai: FakeOpenAI
) -> None:
    async with app_with(tmp_path, fake_openai, max_image_dim=16) as (app, client):
        await seed_model(app, vision=True)
        big = await upload(client, png_bytes((64, 32)), filename="big.png")
        assert big.status_code == 201
        got = await client.get(f"/api/attachments/{big.json()['id']}", headers=as_user("alice"))
        assert decode(got).size == (16, 8)
        small = await upload(client, png_bytes((10, 12)), filename="small.png")  # never upscaled
        got = await client.get(f"/api/attachments/{small.json()['id']}", headers=as_user("alice"))
        assert decode(got).size == (10, 12)


async def test_image_metadata_is_dropped(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app, vision=True)
    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "SECRET-COMMENT")
    source = image_bytes("PNG", (4, 4), pnginfo=info, icc_profile=b"\x00" * 128)
    original = Image.open(io.BytesIO(source))
    assert original.info["Comment"] == "SECRET-COMMENT" and "icc_profile" in original.info
    response = await upload(client, source, filename="tagged.png")
    assert response.status_code == 201
    got = await client.get(f"/api/attachments/{response.json()['id']}", headers=as_user("alice"))
    stored = decode(got)
    assert "Comment" not in stored.info and "icc_profile" not in stored.info
    assert b"SECRET-COMMENT" not in got.content


# --- upload: model gating ----------------------------------------------------


async def test_image_to_non_vision_model_is_422(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app, vision=False)
    response = await upload(client, png_bytes(), filename="pic.png")
    assert response.status_code == 422
    assert response.json()["detail"] == "This model can't see images"
    assert stored_files(app) == []
    text = await upload(client, b"plain text", filename="a.txt")  # control: text is fine
    assert text.status_code == 201


async def test_text_over_context_budget_is_422_with_the_numbers(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    # The reservation is the cap plus the 256-token clamp margin.
    await seed_model(app, context_length=1000, max_output_tokens=400)  # room: 1000-656 = 344
    response = await upload(client, b"x" * 1400, filename="big.txt")  # 350 tokens
    assert response.status_code == 422
    detail = response.json()["detail"]
    for number in ("350", "344", "1000", "656"):
        assert re.search(rf"\b{number}\b", detail), detail
    assert stored_files(app) == []
    assert (await upload(client, b"x" * 1376, filename="fits.txt")).status_code == 201  # == 344
    assert (await upload(client, b"x" * 1380, filename="over.txt")).status_code == 422  # 345


async def test_unknown_or_disabled_model_is_404(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app, enabled=False, vision=True)
    assert (await upload(client, png_bytes())).status_code == 404
    unknown_endpoint = {"endpoint_id": "nope", "model": "test-model"}
    assert (await upload(client, b"text", fields=unknown_endpoint)).status_code == 404
    unknown_model = {"endpoint_id": "ep-1", "model": "other"}
    assert (await upload(client, b"text", fields=unknown_model)).status_code == 404
    assert stored_files(app) == []


async def test_missing_fields_and_malformed_bodies_are_4xx(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    body, content_type = raw_multipart(FIELDS, None)  # no file part
    response = await client.post(
        "/api/attachments",
        content=body,
        headers={"Content-Type": content_type, **UPLOAD_HEADERS, **as_user("alice")},
    )
    assert response.status_code == 422
    assert (await upload(client, b"x", fields={"endpoint_id": "ep-1"})).status_code == 422
    assert (await upload(client, b"x", fields={"model": "test-model"})).status_code == 422
    # No boundary at all, and a raw CR/LF inside a part header — the second
    # is python-multipart's own parse error (a ValueError, not Starlette's
    # MultiPartException) and would be a 500 if only the latter were mapped.
    torn_header = (
        b'--XbOuNdArY\r\nContent-Disposition: form-data; name="a\r\nb"\r\n\r\nx\r\n'
        b"--XbOuNdArY--\r\n"
    )
    for garbage, ctype in (
        (b"not multipart at all", "multipart/form-data"),
        (torn_header, "multipart/form-data; boundary=XbOuNdArY"),
    ):
        response = await client.post(
            "/api/attachments",
            content=garbage,
            headers={"Content-Type": ctype, **UPLOAD_HEADERS, **as_user("alice")},
        )
        assert response.status_code == 400, garbage
    assert stored_files(app) == []


# --- GET: serving, isolation, headers ----------------------------------------


async def test_get_serves_the_owner_with_the_right_headers(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app, vision=True)
    image_id = (await upload(client, png_bytes(), filename="pic.png")).json()["id"]
    text_id = (await upload(client, b"hello", filename="notes.txt")).json()["id"]

    image = await client.get(f"/api/attachments/{image_id}", headers=as_user("alice"))
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/png"
    assert image.headers["content-disposition"].startswith("inline; ")
    assert image.headers["cache-control"] == "private, no-store"
    assert image.headers["x-content-type-options"] == "nosniff"

    text = await client.get(f"/api/attachments/{text_id}", headers=as_user("alice"))
    assert text.status_code == 200 and text.content == b"hello"
    assert text.headers["content-type"] == "text/plain; charset=utf-8"
    assert text.headers["content-disposition"].startswith("attachment; ")
    assert text.headers["cache-control"] == "private, no-store"


async def test_get_by_another_user_and_unknown_are_the_same_404(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    attachment_id = (await upload(client, b"private", filename="mine.txt")).json()["id"]
    foreign = await client.get(f"/api/attachments/{attachment_id}", headers=as_user("bob"))
    missing = await client.get(f"/api/attachments/{uuid4().hex}", headers=as_user("alice"))
    assert foreign.status_code == 404 and missing.status_code == 404
    assert foreign.json() == missing.json()
    admin = await client.get(f"/api/attachments/{attachment_id}", headers=as_admin("carol"))
    assert admin.status_code == 404  # admin group grants no read path
    owner = await client.get(f"/api/attachments/{attachment_id}", headers=as_user("alice"))
    assert owner.status_code == 200  # control


async def test_get_without_identity_is_401(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    attachment_id = (await upload(client, b"private", filename="mine.txt")).json()["id"]
    assert (await client.get(f"/api/attachments/{attachment_id}")).status_code == 401


async def test_get_with_the_file_gone_is_404(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    attachment_id = (await upload(client, b"x", filename="a.txt")).json()["id"]
    row = await fetch_row(app, attachment_id)
    assert row is not None
    (app.state.settings.data_dir / row["stored_path"]).unlink()
    assert (
        await client.get(f"/api/attachments/{attachment_id}", headers=as_user("alice"))
    ).status_code == 404


async def test_filename_is_sanitized_in_the_response_and_the_header(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app, vision=True)
    # Through the wire: an escaped quote, a tab, a C0 control, unicode and a
    # bidi override. Raw CR/LF cannot travel inside a multipart header at all
    # (the parser rejects the body), so the header-level CR/LF case is the
    # unit test on content_disposition above.
    raw_name = b'we\\"ird\ttab\x01 \xc3\xa9 \xe2\x9c\x93\xe2\x80\xae.txt'
    body, content_type = raw_multipart(FIELDS, (raw_name, b"hello"))
    response = await client.post(
        "/api/attachments",
        content=body,
        headers={"Content-Type": content_type, **UPLOAD_HEADERS, **as_user("alice")},
    )
    assert response.status_code == 201, response.text
    assert response.json()["filename"] == 'we"irdtab é ✓.txt'

    got = await client.get(f"/api/attachments/{response.json()['id']}", headers=as_user("alice"))
    header = got.headers["content-disposition"]
    assert "\r" not in header and "\n" not in header
    prefix = "attachment; filename=\"weirdtab  .txt\"; filename*=UTF-8''"
    assert header.startswith(prefix)
    encoded = header[len(prefix) :]
    assert re.fullmatch(r"[A-Za-z0-9._%-]+", encoded)  # percent-encoded, nothing raw
    assert urllib.parse.unquote(encoded) == "weirdtab é ✓.txt"

    image = await upload(client, png_bytes(), filename="ph\u202eoto.png")
    got = await client.get(f"/api/attachments/{image.json()['id']}", headers=as_user("alice"))
    assert got.headers["content-disposition"].startswith('inline; filename="photo.png"')


async def test_stored_path_is_server_named_and_stays_under_data_dir(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    data_dir = app.state.settings.data_dir
    response = await upload(client, b"escape?", filename="../../escape.txt")
    assert response.status_code == 201
    body = response.json()
    assert body["filename"] == "../../escape.txt"  # display only, never a path
    row = await fetch_row(app, body["id"])
    assert row is not None
    assert row["stored_path"] == f"attachments/alice/{body['id']}.txt"
    assert (data_dir / row["stored_path"]).read_bytes() == b"escape?"
    assert not list(data_dir.parent.parent.rglob("escape.txt"))
    assert not list(data_dir.rglob("*.part"))  # the temp file was renamed away

    # A uid that is not a safe path component gets one encoded directory level.
    odd_uid = "b@example.com/../x"
    response = await upload(client, b"odd", uid=odd_uid, filename="odd.txt")
    assert response.status_code == 201
    row = await fetch_row(app, response.json()["id"])
    assert row is not None
    segment = attachments.uid_segment(odd_uid)
    assert "/" not in segment and ".." not in segment
    assert row["stored_path"] == f"attachments/{segment}/{response.json()['id']}.txt"
    assert (data_dir / row["stored_path"]).is_file()
    assert {p.name for p in attachments.attachments_root(data_dir).iterdir()} == {"alice", segment}


# --- janitor -----------------------------------------------------------------


async def test_sweep_orphans_deletes_only_old_unlinked_rows(app: FastAPI) -> None:
    await seed_model(app)
    data_dir = app.state.settings.data_dir
    message_id = await insert_message(data_dir)
    old_orphan, old_orphan_file = await insert_attachment(data_dir, age_s=25 * 3600)
    fresh_orphan, fresh_orphan_file = await insert_attachment(data_dir, age_s=3600)
    linked_old, linked_old_file = await insert_attachment(
        data_dir, age_s=25 * 3600, message_id=message_id
    )
    db = await connect(db_path(data_dir))
    try:
        assert await attachments.sweep_orphans(db, data_dir) == {"count": 1, "bytes": 7}
        assert await attachments.sweep_orphans(db, data_dir) == {"count": 0, "bytes": 0}
    finally:
        await db.close()
    assert await fetch_row(app, old_orphan) is None and not old_orphan_file.exists()
    assert await fetch_row(app, fresh_orphan) is not None and fresh_orphan_file.exists()
    assert await fetch_row(app, linked_old) is not None and linked_old_file.exists()


async def test_run_janitor_sweeps_at_start_and_keeps_sweeping(app: FastAPI) -> None:
    data_dir = app.state.settings.data_dir
    first, first_file = await insert_attachment(data_dir, age_s=0)
    task = asyncio.create_task(attachments.run_janitor(data_dir, interval_s=0.02, older_than_s=0))
    try:
        await wait_until(lambda: not first_file.exists())
        assert await fetch_row(app, first) is None
        second, second_file = await insert_attachment(data_dir, age_s=0)
        await wait_until(lambda: not second_file.exists())  # a later sweep, not just startup
        assert await fetch_row(app, second) is None
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert task.cancelled()


async def test_janitor_cancel_waits_out_a_slow_sweep_without_cancelling_it(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shield lets a mid-sweep cancel WAIT for the sweep; the wait is
    bounded, and at the bound the sweep is abandoned — not cancelled inside
    a DELETE or short of its commit, which a wait_for would do."""
    started = asyncio.Event()
    release = asyncio.Event()
    inner: list[asyncio.Task[None]] = []

    async def parked(data_dir: Path, older_than_s: float, *_: Any) -> None:
        task = asyncio.current_task()
        assert task is not None
        inner.append(task)
        started.set()
        await release.wait()

    monkeypatch.setattr(attachments, "_sweep_once", parked)
    monkeypatch.setattr(attachments, "SWEEP_WIND_DOWN_S", 0.05)
    janitor = asyncio.create_task(
        attachments.run_janitor(app.state.settings.data_dir, interval_s=60)
    )
    await asyncio.wait_for(started.wait(), timeout=3)
    janitor.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(janitor, timeout=3)
    assert janitor.cancelled()
    sweep = inner[0]
    assert not sweep.done()  # abandoned, still parked — not cancelled at the bound
    release.set()
    await asyncio.wait_for(sweep, timeout=3)  # and it can still run to completion


async def test_lifespan_starts_the_janitor_and_cancels_it_at_shutdown(
    settings: Any, fake_openai: FakeOpenAI
) -> None:
    # A 25h-old orphan planted BEFORE startup proves the startup sweep is
    # wired in main.py, not just that run_janitor works in isolation.
    settings.data_dir.mkdir(parents=True)
    await run_migrations(db_path(settings.data_dir))
    _, orphan_file = await insert_attachment(settings.data_dir, age_s=25 * 3600)
    application = create_app(settings, transport=fake_openai.transport)
    async with application.router.lifespan_context(application):
        task = application.state.janitor
        assert not task.done()
        await wait_until(lambda: not orphan_file.exists())
    assert task.cancelled()


# --- CSRF scope --------------------------------------------------------------


async def test_multipart_is_accepted_only_at_the_upload_route(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    assert (await upload(client, b"ok", filename="a.txt")).status_code == 201
    body, content_type = raw_multipart({"endpoint_id": "ep-1", "model": "test-model"}, None)
    # The upload header does not widen the multipart exception to other routes.
    headers = {"Content-Type": content_type, **UPLOAD_HEADERS, **as_user("alice")}
    assert (
        await client.post("/api/conversations", content=body, headers=headers)
    ).status_code == 415
    assert (
        await client.put("/api/conversations/abc/draft", content=body, headers=headers)
    ).status_code == 415
    assert (await client.delete("/api/conversations/abc", headers=headers)).status_code == 415
    # A path that merely starts with the upload route is not the upload route.
    assert (
        await client.post("/api/attachments/x", content=body, headers=headers)
    ).status_code == 415


async def test_cross_site_multipart_upload_is_403(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    response = await upload(
        client, b"ok", filename="a.txt", headers={"Sec-Fetch-Site": "cross-site"}
    )
    assert response.status_code == 403
    assert stored_files(app) == []
    same_origin = await upload(
        client, b"ok", filename="a.txt", headers={"Sec-Fetch-Site": "same-origin"}
    )
    assert same_origin.status_code == 201  # control


async def test_upload_without_the_upload_header_is_403(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """The multipart exemption used to rest on Sec-Fetch-Site alone,
    which a same-site sibling origin passes and a header-less browser skips.
    The second gate is a custom request header no HTML form can set."""
    await seed_model(app)
    missing = await upload(client, b"ok", filename="a.txt", upload_header=False)
    assert missing.status_code == 403
    assert missing.json() == {"detail": "missing upload header"}
    # A same-site form post is exactly the hole: Sec-Fetch-Site passes, the
    # header gate does not.
    same_site = await upload(
        client,
        b"ok",
        filename="a.txt",
        upload_header=False,
        headers={"Sec-Fetch-Site": "same-site"},
    )
    assert same_site.status_code == 403
    wrong = await upload(client, b"ok", filename="a.txt", headers={"X-Bungalow-Upload": "0"})
    assert wrong.status_code == 403
    assert stored_files(app) == []
    assert (await upload(client, b"ok", filename="a.txt")).status_code == 201  # control


# --- logging -----------------------------------------------------------------


async def test_upload_logs_carry_neither_filename_nor_content(
    app: FastAPI, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    await seed_model(app)
    with caplog.at_level(logging.DEBUG, logger="bungalow"):
        ok = await upload(client, b"SECRET-CONTENT-7c1b line\n", filename="SECRET-NAME-4f9a.txt")
        assert ok.status_code == 201
        rejected = await upload(client, b"\xff\xfe SECRET-BIN-9e2d", filename="SECRET-NAME-2.bin")
        assert rejected.status_code == 415
    messages = [
        record.getMessage() for record in caplog.records if record.name.startswith("bungalow")
    ]
    assert any(ok.json()["id"] in message for message in messages)  # control: something was logged
    for message in messages:
        assert "SECRET-" not in message, message


# --- rows that own no bytes (M9.2a) ------------------------------------------
# An attachment may reference a project file version instead of owning a
# file; nothing creates one yet, so these rows are made by hand.


async def insert_version(
    data_dir: Path, *, uid: str = "alice", hidden: bool = False
) -> tuple[str, Path]:
    """A project, a file entry and one version on its own blob (row and
    file) for ``uid``; returns the version id and the blob's path."""
    now = datetime.now(UTC).isoformat()
    project_id, entry_id, version_id, blob_id = (uuid4().hex for _ in range(4))
    blob = filestore.blob_path(data_dir, blob_id)
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(b"project bytes")
    db = await connect(db_path(data_dir))
    try:
        await db.execute(
            "INSERT OR IGNORE INTO users (uid, username, is_seen_admin, last_seen)"
            " VALUES (?, ?, 0, ?)",
            (uid, uid, now),
        )
        await db.execute(
            "INSERT INTO projects (id, owner_uid, name, created_at, updated_at)"
            " VALUES (?, ?, 'P', ?, ?)",
            (project_id, uid, now, now),
        )
        await db.execute(
            "INSERT INTO project_entries (id, project_id, owner_uid, parent_id, kind, name,"
            " name_key, created_at, updated_at) VALUES (?, ?, ?, NULL, 'file', 'a.txt', 'a.txt',"
            " ?, ?)",
            (entry_id, project_id, uid, now, now),
        )
        await db.execute(
            "INSERT INTO file_blobs (id, owner_uid, sha256, size, created_at)"
            " VALUES (?, ?, ?, 13, ?)",
            (blob_id, uid, blob_id, now),
        )
        await db.execute(
            "INSERT INTO project_file_versions (id, project_id, owner_uid, entry_id, number,"
            " blob_id, size, action, reader, hidden_at, created_at)"
            " VALUES (?, ?, ?, ?, 1, ?, 13, 'uploaded', 'text', ?, ?)",
            (version_id, project_id, uid, entry_id, blob_id, now if hidden else None, now),
        )
        await db.commit()
    finally:
        await db.close()
    return version_id, blob


async def insert_byteless(
    data_dir: Path,
    version_id: str,
    *,
    uid: str = "alice",
    age_s: float = 0,
    message_id: str | None = None,
) -> str:
    attachment_id = uuid4().hex
    created = (datetime.now(UTC) - timedelta(seconds=age_s)).isoformat(timespec="microseconds")
    db = await connect(db_path(data_dir))
    try:
        await db.execute(
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, token_estimate, created_at, version_id)"
            " VALUES (?, ?, ?, 'text', 'a.txt', 'text/plain', 13, NULL, 4, ?, ?)",
            (attachment_id, message_id, uid, created, version_id),
        )
        await db.commit()
    finally:
        await db.close()
    return attachment_id


async def version_exists(data_dir: Path, version_id: str) -> bool:
    db = await connect(db_path(data_dir))
    try:
        cursor = await db.execute(
            "SELECT 1 FROM project_file_versions WHERE id = ?", (version_id,)
        )
        return await cursor.fetchone() is not None
    finally:
        await db.close()


def test_a_row_without_stored_bytes_resolves_to_nothing(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no stored bytes"):
        attachments.stored_file(tmp_path, None)
    real = attachments.write_file(tmp_path, "attachments/u/a.txt", b"x")
    assert attachments.delete_files(tmp_path, [None, "", "attachments/u/a.txt"]) == 1
    assert not real.exists()


async def test_a_version_row_is_served_and_sent_until_its_blob_is_gone(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    from bungalow.turnrun import _history_message

    data_dir = app.state.settings.data_dir
    version_id, blob = await insert_version(data_dir)
    attachment_id = await insert_byteless(data_dir, version_id)
    db = await connect(db_path(data_dir))
    try:
        await db.execute(
            "UPDATE project_file_versions SET text_encoding = 'utf-8' WHERE id = ?", (version_id,)
        )
        await db.commit()
    finally:
        await db.close()

    async def row_and_message() -> tuple[httpx.Response, dict[str, Any]]:
        db = await connect(db_path(data_dir))
        try:
            cursor = await db.execute(
                f"SELECT {attachments.ATTACHMENT_ROW} FROM attachments a"
                f"{attachments.VERSION_JOIN} WHERE a.id = ?",
                (attachment_id,),
            )
            row = await cursor.fetchone()
        finally:
            await db.close()
        message = await _history_message(
            {"role": "user", "content": "read this"}, [row], data_dir, vision=True
        )
        response = await client.get(
            f"/api/attachments/{attachment_id}", headers=as_user("alice")
        )
        return response, message

    response, message = await row_and_message()
    assert (response.status_code, response.content) == (200, b"project bytes")
    assert message["content"] == "read this" + attachments.inline_text_block(
        "a.txt", "project bytes"
    )
    blob.unlink()
    response, message = await row_and_message()
    assert response.status_code == 404
    assert message["content"] == "read this\n\n[Attached file: a.txt — no longer available]"


async def test_the_janitor_releases_a_hidden_version_with_its_last_staged_row(
    app: FastAPI,
) -> None:
    data_dir = app.state.settings.data_dir
    hidden, hidden_blob = await insert_version(data_dir, hidden=True)
    visible, visible_blob = await insert_version(data_dir)
    stale_hidden = await insert_byteless(data_dir, hidden, age_s=25 * 3600)
    stale_visible = await insert_byteless(data_dir, visible, age_s=25 * 3600)
    fresh_hidden_version, fresh_blob = await insert_version(data_dir, hidden=True)
    fresh = await insert_byteless(data_dir, fresh_hidden_version, age_s=60)
    old_file_row, old_file = await insert_attachment(data_dir, age_s=25 * 3600)
    db = await connect(db_path(data_dir))
    try:
        # Three rows; only the plain upload owned a file (7 bytes).
        assert await attachments.sweep_orphans(db, data_dir) == {"count": 3, "bytes": 7}
    finally:
        await db.close()
    for gone in (stale_hidden, stale_visible, old_file_row):
        assert await fetch_row(app, gone) is None
    assert not old_file.exists()
    # The hidden version lost its last reference: released, blob and all.
    assert not await version_exists(data_dir, hidden) and not hidden_blob.exists()
    # A visible version is the user's file: only the staged row went.
    assert await version_exists(data_dir, visible) and visible_blob.exists()
    # A row too young to sweep still holds its hidden version.
    assert await fetch_row(app, fresh) is not None
    assert await version_exists(data_dir, fresh_hidden_version) and fresh_blob.exists()


async def test_chat_delete_releases_what_its_attachments_kept(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    data_dir = app.state.settings.data_dir
    message_id = await insert_message(data_dir)
    hidden, hidden_blob = await insert_version(data_dir, hidden=True)
    visible, visible_blob = await insert_version(data_dir)
    await insert_byteless(data_dir, hidden, message_id=message_id)
    await insert_byteless(data_dir, visible, message_id=message_id)
    _, linked_file = await insert_attachment(data_dir, age_s=0, message_id=message_id)
    db = await connect(db_path(data_dir))
    try:
        cursor = await db.execute(
            "SELECT conversation_id FROM messages WHERE id = ?", (message_id,)
        )
        conversation_id = (await cursor.fetchone())[0]
    finally:
        await db.close()
    response = await client.delete(
        f"/api/conversations/{conversation_id}",
        headers={**as_user("alice"), "Content-Type": "application/json"},
    )
    assert response.status_code == 204
    db = await connect(db_path(data_dir))
    try:
        cursor = await db.execute("SELECT COUNT(*) FROM attachments")
        assert (await cursor.fetchone())[0] == 0
    finally:
        await db.close()
    assert not linked_file.exists()
    assert not await version_exists(data_dir, hidden) and not hidden_blob.exists()
    assert await version_exists(data_dir, visible) and visible_blob.exists()
