"""The project file store (M9.2a): per-user content blobs on disk, the name
rules for files and folders, the streamed write, classification into
readers, the quota and disk reckoning, and the release of versions nothing
needs any more — plus the transaction bodies every writer shares (the
upload, a model's tool writes, the Files delete), the text a model's write
computes, and taking a turn's writes back. ``routes.files`` is the HTTP
surface.

Layout under the data dir (a backup needs everything but ``cache/`` and
``*.part``)::

    project-files/incoming/<upload_id>.part   streamed temp files
    project-files/blobs/<id[:2]>/<id>         immutable bytes, id = file_blobs.id
    cache/previews/<blob_id>/                 derived copies only
    cache/attachments/<blob_id>/              attachment pictures (``bungalow.copies``)

A blob's path is a random id — never a user-supplied name, never reused — so
no lock has to order an unlink against a rename. Content finds a blob through
the database (``UNIQUE(owner_uid, sha256)``), per user: dedup never crosses
users. Invariant: a ``file_blobs`` row exists only while a version references
it (or inside the transaction creating both), and every path that deletes
versions ends with ``gc_blobs`` in the same transaction and unlinks the
returned ids after its commit.

The janitor's store jobs live here too (``sweep_store``, ``sweep_cache``:
they read the database and never write it), with the admin's Clear preview
cache (``clear_cache``), and so does the operator's way past the janitor's
brake: ``python -m bungalow.filestore orphans [--delete]`` (the admin's stray
review, ``routes.admin_disk``, is the other).

Logs carry ids, counts and sizes, never names or hashes: a hash lets someone
confirm that a user holds a known file.
"""

import argparse
import asyncio
import bisect
import codecs
import contextlib
import functools
import hashlib
import io
import itertools
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import sys
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any
from uuid import uuid4

import aiosqlite
from fastapi import FastAPI
from PIL import Image

from bungalow import attachments, blobcrypt, codec, crypto, gates, keyring, upstream
from bungalow.config import load_settings
from bungalow.db import connect, db_path
from bungalow.log import logger

STORE_DIR = "project-files"
CACHE_DIR = "cache"
PREVIEWS_DIR = "previews"
MIB = 1024 * 1024

NAME_MAX_CHARS = 255
DEPTH_MAX = 16
# Row caps beside the byte quota: restores, identical re-uploads and empty
# files add rows but no bytes.
ENTRIES_PER_PROJECT_MAX = 5000
ENTRIES_PER_PERSON_MAX = 50000
VERSIONS_PER_FILE_MAX = 1000
VERSIONS_PER_PERSON_MAX = 100000
BATCH_MAX = 500
# Store uploads streaming at once, app-wide; one per person on top.
STORE_UPLOAD_CONCURRENCY = 4
UPLOAD_IDLE_TIMEOUT_S = 30.0
UPLOAD_FLOOR_BPS = 2 * 1024
# The stream is coalesced into writes of this size, or flushed this long
# after the previous write — which also keeps a slow upload's .part mtime
# fresh for the janitor.
FLUSH_BYTES = MIB
FLUSH_INTERVAL_S = 5.0
# Every this many bytes: fdatasync, drop the written pages from the page
# cache (both are charged to the container's cgroup), re-check the disk.
CHECKPOINT_BYTES = 64 * MIB
HEAD_BYTES = 64 * 1024
# Pillow reads some crafted files (WebP, PNG) whole at open: nothing larger
# is ever handed to it.
IMAGE_READER_MAX_BYTES = 64 * MIB
# The classifier revision that set a version's reader fields; a later reader
# bumps it and re-classifies older rows from their immutable bytes.
READER_REV = 1
FILE_MODE = 0o644
DIR_MODE = 0o755
# How long shutdown waits for upload finalizers still committing.
FINALIZE_WIND_DOWN_S = 5.0
# The text preview: the first this many bytes, cut on a character boundary.
TEXT_PREVIEW_MAX_BYTES = MIB
VERSIONS_PAGE = 50
# The janitor. In-flight temp files (.part uploads, .tmp- render scratch)
# older than this are abandoned: a live upload rewrites its .part at least
# every FLUSH_INTERVAL_S or dies at the idle timeout.
PART_TTL_S = 3600
# A blob file with no row is deleted once older than this and not live —
# unless more than ORPHAN_BRAKE_MIN of them are over ORPHAN_BRAKE_FRACTION
# of all blob files, or file_blobs is empty: a lost, recreated or restored
# database must never let the janitor wipe the store (rsync -t restores old
# mtimes, so the grace alone can't be trusted).
BLOB_GRACE_S = 3600
ORPHAN_BRAKE_MIN = 20
ORPHAN_BRAKE_FRACTION = 0.25
# Renditions unused this long are removed; a cache hit refreshes the mtime
# at most this often.
CACHE_IDLE_S = 30 * 24 * 3600
CACHE_TOUCH_S = 3600
# The cache sits outside the quota and a tiny crafted PDF can render to
# thousands of times its size: a PDF preview stops after the page that takes
# its set past PREVIEW_SET_MAX_BYTES, and past CACHE_BUDGET_BYTES the least
# recently used renditions go until the cache is under CACHE_EVICT_TO of it
# (one used within CACHE_TOUCH_S only while it is still over the budget).
PREVIEW_SET_MAX_BYTES = 64 * MIB
CACHE_BUDGET_BYTES = 8 * 1024 * MIB
CACHE_EVICT_TO = 0.8
_ID_BATCH = 500

# Validated in code rather than by CHECK constraints (see migration 016).
READERS = frozenset({"text", "image", "pdf", "stored"})
READER_NOTES = frozenset(
    {
        "pdf_encrypted",
        "pdf_unreadable",
        "image_too_large",
        "heif",
        "office",
        "archive",
        "utf16_no_bom",
        "not_utf8",
        "binary",
    }
)
# A person's own: uploaded, replaced, restored, hand_edited. A model's tool:
# created, written, edited, appended. Undo or Stop putting a file back: reverted.
ACTIONS = frozenset(
    {
        "uploaded",
        "replaced",
        "restored",
        "hand_edited",
        "created",
        "written",
        "edited",
        "appended",
        "reverted",
    }
)
# text_encoding → the Python codec that reads the stored bytes back.
TEXT_CODECS = {"utf-8": "utf-8", "utf-8-bom": "utf-8-sig", "utf-16": "utf-16", "utf-32": "utf-32"}

LOW_DISK_MESSAGE = (
    "The server is low on disk space, so uploads and file changes are paused. Tell the admin."
)
NAME_MESSAGES = {
    "empty": "A name can't be empty.",
    "dot": "A name can't be . or ..",
    "slash": "A name can't contain / or \\.",
    "too_long": f"A name can be at most {NAME_MAX_CHARS} characters.",
    "bad_character": "That name contains a character that can't be stored.",
    "invisible": "A name needs at least one visible character.",
    "no_free_name": "There's no free name for a copy here. Rename something first.",
}

_ID = re.compile(r"[0-9a-f]{32}")


def new_id() -> str:
    return uuid4().hex


def is_id(value: object) -> bool:
    """Whether ``value`` has the shape of a store id (32 lowercase hex)."""
    return isinstance(value, str) and _ID.fullmatch(value) is not None


# --- paths and modes ---------------------------------------------------------


def _checked_id(item_id: str) -> str:
    if not isinstance(item_id, str) or not _ID.fullmatch(item_id):
        raise ValueError("not a store id")
    return item_id


def _confined(root: Path, relative: str) -> Path:
    base = root.resolve()
    candidate = (base / relative).resolve()
    if candidate == base or not candidate.is_relative_to(base):
        raise ValueError("path escapes its root")
    return candidate


def blob_path(data_dir: Path, blob_id: str) -> Path:
    _checked_id(blob_id)
    return _confined(data_dir / STORE_DIR / "blobs", f"{blob_id[:2]}/{blob_id}")


def part_path(data_dir: Path, upload_id: str) -> Path:
    return _confined(data_dir / STORE_DIR / "incoming", f"{_checked_id(upload_id)}.part")


def preview_dir(data_dir: Path, blob_id: str) -> Path:
    return _confined(data_dir / CACHE_DIR / PREVIEWS_DIR, _checked_id(blob_id))


def make_dirs(path: Path) -> bool:
    """Create ``path`` and its missing parents at ``DIR_MODE`` whatever the
    umask (a backup or other reader may run as another uid). True when
    ``path`` itself was created by this call."""
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    created = False
    for directory in reversed(missing):
        try:
            os.mkdir(directory, DIR_MODE)
        except FileExistsError:
            continue
        os.chmod(directory, DIR_MODE)
        created = directory == path
    return created


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def place_blob(data_dir: Path, source: Path, blob_id: str) -> None:
    """Rename ``source`` to ``blob_id``'s path durably — the rename, the
    fan-out directory's fsync, and ``blobs/``'s when that directory is new —
    so the bytes are on disk under their final name before any row says so."""
    target = blob_path(data_dir, blob_id)
    created = make_dirs(target.parent)
    os.replace(source, target)
    _fsync_dir(target.parent)
    if created:
        _fsync_dir(target.parent.parent)


def heal_blob(data_dir: Path, new_blob_id: str, existing_blob_id: str) -> bool:
    """A dedup hit onto a blob whose file is gone: move the new bytes (the
    same content) into its place. True when it healed."""
    if blob_path(data_dir, existing_blob_id).exists():
        return False
    place_blob(data_dir, blob_path(data_dir, new_blob_id), existing_blob_id)
    return True


def unlink_blobs(data_dir: Path, blob_ids: Iterable[str]) -> int:
    """Best-effort: each blob's file, its preview directory and its
    attachment copies (a released blob has no version, so no attachment row
    can want them). Call only after the commit that removed the rows.
    Missing files are skipped; failures are counted and logged as counts.
    Returns the files removed."""
    from bungalow import copies  # copies imports this module

    removed = failed = 0
    for blob_id in blob_ids:
        try:
            blob_path(data_dir, blob_id).unlink()
            removed += 1
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            failed += 1
        for directory in (preview_dir, copies.copy_dir):
            try:
                shutil.rmtree(directory(data_dir, blob_id))
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                failed += 1
    if failed:
        logger.warning("project blob cleanup: %d removed, %d failed", removed, failed)
    return removed


# --- names -------------------------------------------------------------------


class InvalidName(ValueError):
    """``reason`` is one of ``NAME_MESSAGES``' keys."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_DROP_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})
_DROP_CHARS = attachments._BIDI_CONTROLS | {"\ufeff"}
_HANGUL_FILLERS = frozenset("\u115f\u1160\u3164\uffa0")


def has_surrogate(text: str) -> bool:
    """A lone surrogate (what JSON's ``"\\ud800"`` decodes to) — sqlite
    cannot encode one and fails with a 500."""
    return any("\ud800" <= ch <= "\udfff" for ch in text)


# Unicode's stream-safe format (UAX #15) allows 30; real text has a handful.
MARKS_MAX = 64


@functools.cache
def _long_marks() -> re.Pattern[str]:
    marks = [cp for cp in range(0x300, sys.maxunicode + 1) if unicodedata.combining(chr(cp))]
    spans: list[list[int]] = []
    for cp in marks:
        if spans and cp == spans[-1][1] + 1:
            spans[-1][1] = cp
        else:
            spans.append([cp, cp])
    inside = "".join(f"{re.escape(chr(a))}-{re.escape(chr(b))}" for a, b in spans)
    return re.compile(f"[{inside}]{{{MARKS_MAX + 1}}}")


def normal(text: str) -> str:
    """``text`` in NFC, line by line as it is where a line holds more than
    ``MARKS_MAX`` combining marks in a row: normalising sorts a run of them in
    quadratic time, in one call nothing can interrupt, so a crafted megabyte
    would hold every thread for minutes."""
    long = _long_marks()
    if long.search(text) is None:
        return unicodedata.normalize("NFC", text)
    return "\n".join(
        line if long.search(line) else unicodedata.normalize("NFC", line)
        for line in text.split("\n")
    )


def clean_name(raw: str) -> str:
    """The displayed name, or ``InvalidName``: NFC; controls, line and
    paragraph separators, bidi controls and U+FEFF dropped; trimmed; refused
    (never truncated — a name is an address) when empty, ``.``/``..``,
    containing ``/`` or ``\\``, longer than ``NAME_MAX_CHARS``, or holding a
    lone surrogate. ZWJ and ZWNJ stay: emoji and several scripts need them."""
    if has_surrogate(raw):
        raise InvalidName("bad_character")
    kept = "".join(
        ch
        for ch in raw
        if unicodedata.category(ch) not in _DROP_CATEGORIES and ch not in _DROP_CHARS
    )
    if len(kept) > 4 * NAME_MAX_CHARS:  # before the normalising, see ``normal``
        raise InvalidName("too_long")
    name = unicodedata.normalize("NFC", kept).strip()
    if not name:
        raise InvalidName("empty")
    if name in (".", ".."):
        raise InvalidName("dot")
    if "/" in name or "\\" in name:
        raise InvalidName("slash")
    if len(name) > NAME_MAX_CHARS:
        raise InvalidName("too_long")
    return name


# With category Cf and the Hangul fillers, these cover every
# Default_Ignorable_Code_Point — the unassigned ones in its blocks too, so a
# later Unicode can't open a gap.
_IGNORABLE_RANGES = (
    (0x034F, 0x034F),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x2060, 0x206F),
    (0xFE00, 0xFE0F),
    (0xFFF0, 0xFFF8),
    (0xE0000, 0xE0FFF),
)


def _ignorable(ch: str) -> bool:
    cp = ord(ch)
    return (
        unicodedata.category(ch) == "Cf"
        or ch in _HANGUL_FILLERS
        or any(low <= cp <= high for low, high in _IGNORABLE_RANGES)
    )


def _blank(ch: str) -> bool:
    """Draws nothing on its own: whitespace, the Braille blank, a
    combining mark."""
    return ch.isspace() or ch == "\u2800" or unicodedata.category(ch) in ("Mn", "Me")


def name_key(name: str) -> str:
    """What makes two names the same name in one folder:
    ``NFKC(casefold(NFKC(name without ignorables)))``, trimmed. Invisible
    characters can't make a look-alike twin, fullwidth and compatibility
    forms fold, and ``ß`` meets ``ss`` (SQLite's NOCASE folds ASCII only,
    hence Python). A name of nothing but blanks is ``InvalidName("invisible")``,
    judged before NFKC, which splits a spacing accent (``¨``, ``‾``) into a
    space and a combining mark."""
    visible = "".join(ch for ch in name if not _ignorable(ch)).strip()
    if all(_blank(ch) for ch in visible):
        raise InvalidName("invisible")
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", visible).casefold())


def stored_key(project_id: str | None, key: str) -> str:
    """``name_key`` as the database holds it: the key itself for a plain
    project, a keyed digest of it for an encrypted one (the unique index and
    every lookup compare digests; the names stay sealed)."""
    if not codec.is_encrypted(project_id):
        return key
    assert project_id is not None
    return crypto.keyed_digest(keyring.key_for(project_id), "names", key.encode())


def stored_digest(project_id: str | None, sha256: str) -> str:
    """``file_blobs.sha256`` as stored: keyed for an encrypted project, so its
    blobs dedup only among themselves and reveal nothing about the bytes."""
    if not codec.is_encrypted(project_id):
        return sha256
    assert project_id is not None
    return crypto.keyed_digest(keyring.key_for(project_id), "blob-id", sha256.encode())


def row_key(project_id: str | None, row: Mapping[str, Any]) -> str:
    """A row's plain ``name_key``, for sorting and comparing in Python."""
    return name_key(row["name"]) if codec.is_encrypted(project_id) else row["name_key"]


def plain_rows(project_id: str | None, rows: Sequence[Any]) -> Sequence[Any]:
    """Entry rows with ``name_key`` as the plain key, for plans that compare
    and sort keys in Python."""
    if not codec.is_encrypted(project_id):
        return rows
    return [
        {**{name: row[name] for name in row.keys()}, "name_key": name_key(row["name"])}  # noqa: SIM118 (a Row iterates values)
        for row in rows
    ]


def open_blob(path: Path, project_id: str | None) -> IO[bytes]:
    """A stored file's plaintext, sealed exactly when its project is encrypted."""
    return blobcrypt.open_file(path, sealing(project_id))


def sealing(project_id: str | None) -> str | None:
    """The project an entry's files are sealed for: None for a plain one."""
    return project_id if codec.is_encrypted(project_id) else None


def name_clash(exc: sqlite3.IntegrityError) -> bool:
    """A UNIQUE clash on a folder's names, not a trigger's refusal."""
    return "UNIQUE" in str(exc) or "idx_entries_name" in str(exc)


def keep_both_name(name: str, kind: str, taken: set[str]) -> str:
    """``stem (n)ext`` for the first n in 2…999 whose key is not in
    ``taken`` (the folder's keys). A file splits at its last dot past the
    first character (``.env`` stays whole); a folder never splits. The stem
    is shortened to stay within ``NAME_MAX_CHARS``."""
    stem, ext = name, ""
    dot = name.rfind(".")
    if kind == "file" and dot > 0 and len(name) - dot + len(" (999)") < NAME_MAX_CHARS:
        stem, ext = name[:dot], name[dot:]
    for number in range(2, 1000):
        suffix = f" ({number}){ext}"
        candidate = stem[: NAME_MAX_CHARS - len(suffix)] + suffix
        if name_key(candidate) not in taken:
            return candidate
    raise InvalidName("no_free_name")


def version_name(name: str, number: int) -> str:
    """An older version's download name: ``stem (version N)ext``."""
    dot = name.rfind(".")
    stem, ext = (name[:dot], name[dot:]) if dot > 0 else (name, "")
    return f"{stem} (version {number}){ext}"


# --- the streamed write ------------------------------------------------------


class StreamSink:
    """A new ``.part`` file being streamed: bytes written through, counted
    and hashed, the first ``HEAD_BYTES`` kept, and text validated
    incrementally (the codec from the first bytes: a UTF-32 BOM before a
    UTF-16 one, then the UTF-8 BOM, else UTF-8; text fails on a decode
    error or a NUL). Synchronous — the route calls it through
    ``asyncio.to_thread``. The lock orders ``discard`` after a write still
    running in its thread, so a descriptor is never closed, and its number
    reused, under a write."""

    def __init__(self, path: Path, project_id: str | None = None) -> None:
        make_dirs(path.parent)
        self._sealed = (
            blobcrypt.SealedWriter(path, project_id) if sealing(project_id) else None
        )
        self._fd: int | None = (
            self._sealed.fileno()
            if self._sealed is not None
            else os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC, FILE_MODE)
        )
        os.fchmod(self._fd, FILE_MODE)
        self.project_id = project_id
        self._lock = threading.Lock()
        self._hash = hashlib.sha256()
        self.size = 0
        self.head = b""
        self.unsynced = 0
        self.text_ok = True
        self.text_encoding: str | None = None
        self.text_chars = 0
        self._pending = b""
        self._decoder: codecs.IncrementalDecoder | None = None

    @property
    def sha256(self) -> str:
        return self._hash.hexdigest()

    def _open_fd(self) -> int:
        if self._fd is None:
            raise ValueError("stream sink is closed")
        return self._fd

    def write(self, data: bytes | bytearray) -> None:
        with self._lock:
            fd = self._open_fd()
            if self._sealed is not None:
                self._sealed.write(data)
            else:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view) :]
            self._hash.update(data)
            self.size += len(data)
            self.unsynced += len(data)
            if len(self.head) < HEAD_BYTES:
                self.head += bytes(data[: HEAD_BYTES - len(self.head)])
            self._feed_text(data)

    def checkpoint(self) -> None:
        """Flush what is written and drop it from the page cache."""
        with self._lock:
            fd = self._open_fd()
            if self._sealed is not None:
                self._sealed.sync()
            else:
                os.fdatasync(fd)
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            self.unsynced = 0

    def close(self) -> None:
        """Finish the text check, fsync and close."""
        with self._lock:
            fd = self._open_fd()
            self._finish_text()
            if self._sealed is not None:
                self._sealed.close()
            else:
                os.fsync(fd)
                os.close(fd)
            self._fd = None

    def discard(self) -> None:
        with self._lock:
            if self._fd is not None:
                with contextlib.suppress(OSError):
                    if self._sealed is not None:
                        self._sealed.abandon()
                    else:
                        os.close(self._fd)
                self._fd = None

    def _feed_text(self, data: bytes | bytearray) -> None:
        if not self.text_ok:
            return
        if self._decoder is None:
            self._pending += data
            if len(self._pending) < 4:
                return
            data, self._pending = self._pending, b""
            self._start_text(data)
        self._decode(data, final=False)

    def _finish_text(self) -> None:
        if not self.text_ok:
            return
        if self._decoder is None:
            data, self._pending = self._pending, b""
            self._start_text(data)
            self._decode(data, final=True)
        else:
            self._decode(b"", final=True)

    def _start_text(self, head: bytes) -> None:
        if head.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
            self.text_encoding = "utf-32"
        elif head.startswith((b"\xff\xfe", b"\xfe\xff")):
            self.text_encoding = "utf-16"
        elif head.startswith(codecs.BOM_UTF8):
            self.text_encoding = "utf-8-bom"
        else:
            self.text_encoding = "utf-8"
        self._decoder = codecs.getincrementaldecoder(TEXT_CODECS[self.text_encoding])("strict")

    def _decode(self, data: bytes | bytearray, *, final: bool) -> None:
        decoder = self._decoder
        if decoder is None:
            return
        try:
            text = decoder.decode(data, final)
        except UnicodeDecodeError:
            text = "\x00"
        if "\x00" in text:
            self.text_ok = False
            self.text_encoding = None
            self.text_chars = 0
            self._decoder = None
            return
        self.text_chars += len(text)


# --- readers -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Reader:
    """A version's reader fields: derived from its bytes (and, for Office
    packages, its name), never bytes themselves."""

    reader: str
    reader_note: str | None = None
    format: str | None = None
    text_encoding: str | None = None
    text_chars: int | None = None
    pdf_pages: int | None = None
    image_width: int | None = None
    image_height: int | None = None


_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "PNG"),
    (b"\xff\xd8\xff", "JPEG"),
    (b"GIF87a", "GIF"),
    (b"GIF89a", "GIF"),
    (b"BM", "BMP"),
    (b"II*\x00", "TIFF"),
    (b"MM\x00*", "TIFF"),
)
_ARCHIVE_MAGIC = (
    (b"PK\x03\x04", "ZIP"),
    (b"PK\x05\x06", "ZIP"),
    (b"PK\x07\x08", "ZIP"),
    (b"\x1f\x8b", "GZIP"),
    (b"7z\xbc\xaf\x27\x1c", "7Z"),
    (b"Rar!\x1a\x07", "RAR"),
    (b"\xfd7zXZ\x00", "XZ"),
    (b"BZh", "BZIP2"),
    (b"\x28\xb5\x2f\xfd", "ZSTD"),
)
_OFFICE_EXTENSIONS = (".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".epub")


def image_magic(head: bytes) -> str | None:
    """The image format ``head``'s magic bytes name, or None. Magic only:
    nothing is parsed."""
    for prefix, name in _IMAGE_MAGIC:
        if head.startswith(prefix):
            return name
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "WEBP"
    if head[4:8] == b"ftyp" and head[8:12] in (b"avif", b"avis"):
        return "AVIF"
    return None


def archive_format(head: bytes) -> str | None:
    for prefix, name in _ARCHIVE_MAGIC:
        if head.startswith(prefix):
            return name
    if head[257:262] == b"ustar":
        return "TAR"
    return None


def _image_header(path: Path, project_id: str | None = None) -> tuple[str, int, int] | None:
    try:
        with (
            open_blob(path, project_id) as handle,
            Image.open(handle, formats=attachments.IMAGE_FORMATS) as image,
        ):
            name = "JPEG" if image.format == "MPO" else str(image.format)
            return name, image.width, image.height
    except Exception:  # noqa: BLE001 — any plugin failure means "not an image"
        return None


async def classify(
    part: Path, sink: StreamSink, name: str, *, app: FastAPI, uid: str
) -> Reader:
    """The reader fields for the finished ``.part``; first match wins. A
    ``%PDF-`` head is ``pdf`` with its page count left for the first
    preview. Pillow sees a file only when its magic names an image and it
    is at most ``IMAGE_READER_MAX_BYTES``, on the transcode pool under the
    user's decode gate; a header over ``attachments.MAX_IMAGE_PIXELS`` is
    stored only. Then HEIF, valid text (empty files included), an oversized
    image, an Office package (ZIP plus its extension), an archive, UTF-16
    without a BOM, text-like bytes that aren't UTF-8, and binary."""
    head = sink.head
    if head.startswith(b"%PDF-"):
        return Reader("pdf", format="PDF")
    magic = image_magic(head)
    if magic is not None and sink.size <= IMAGE_READER_MAX_BYTES:
        async with gates.decode_gate(app, uid):
            header = await gates.in_pool(
                gates.TRANSCODE_POOL, _image_header, part, sink.project_id
            )
        if header is not None:
            fmt, width, height = header
            if width * height > attachments.MAX_IMAGE_PIXELS:
                return Reader(
                    "stored", "image_too_large", fmt, image_width=width, image_height=height
                )
            return Reader("image", None, fmt, image_width=width, image_height=height)
    if attachments._looks_heif(head):
        return Reader("stored", "heif", "HEIF")
    if sink.text_ok:
        return Reader(
            "text", None, "Text", text_encoding=sink.text_encoding, text_chars=sink.text_chars
        )
    if magic is not None and sink.size > IMAGE_READER_MAX_BYTES:
        return Reader("stored", "image_too_large", magic)
    archive = archive_format(head)
    if archive == "ZIP" and name.lower().endswith(_OFFICE_EXTENSIONS):
        return Reader("stored", "office", name.rsplit(".", 1)[1].upper())
    if archive is not None:
        return Reader("stored", "archive", archive)
    if not head.startswith(attachments._UTF16_BOMS) and attachments._looks_utf16(head):
        return Reader("stored", "utf16_no_bom")
    if b"\x00" not in head:
        return Reader("stored", "not_utf8")
    return Reader("stored", "binary")


# --- quota and disk ----------------------------------------------------------


@dataclass(slots=True)
class UploadSlot:
    """A store upload in flight (``app.state.store_uploads``, keyed by uid):
    what it declared, how much of that is on disk, and the project it goes
    into (the admin's cleanup leaves that project alone)."""

    upload_id: str
    declared: int
    received: int = 0
    project_id: str | None = None


async def used_bytes(db: aiosqlite.Connection, uid: str) -> int:
    """The person's quota figure: their distinct blobs, kept and hidden
    versions alike, identical bytes once."""
    async with db.execute(
        "SELECT COALESCE(SUM(size), 0) FROM file_blobs WHERE owner_uid = ?", (uid,)
    ) as cursor:
        return int((await cursor.fetchone())[0])


async def person_counts(db: aiosqlite.Connection, uid: str) -> tuple[int, int]:
    """``(entries, versions)`` the person holds across their projects."""
    async with db.execute(
        "SELECT (SELECT COUNT(*) FROM project_entries WHERE owner_uid = ?),"
        " (SELECT COUNT(*) FROM project_file_versions WHERE owner_uid = ?)",
        (uid, uid),
    ) as cursor:
        row = await cursor.fetchone()
    return int(row[0]), int(row[1])


def free_bytes(data_dir: Path) -> int:
    return shutil.disk_usage(data_dir).free


def reserved_bytes(uploads: Mapping[str, UploadSlot]) -> int:
    """What the uploads in flight still have to write."""
    return sum(max(0, slot.declared - slot.received) for slot in uploads.values())


def headroom(data_dir: Path, uploads: Mapping[str, UploadSlot], min_free_bytes: int) -> int:
    """Free space on the data disk past the floor, once the uploads in
    flight are reserved; negative when short."""
    return free_bytes(data_dir) - reserved_bytes(uploads) - min_free_bytes


def disk_ok(
    data_dir: Path, uploads: Mapping[str, UploadSlot], min_free_bytes: int, extra: int = 0
) -> bool:
    """Whether ``extra`` more bytes still leave the floor free. A new store
    upload registers its slot before asking, so concurrent uploads can't all
    pass against the same free figure."""
    return headroom(data_dir, uploads, min_free_bytes) - extra >= 0


# --- release -----------------------------------------------------------------


async def gc_blobs(db: aiosqlite.Connection, uid: str) -> list[str]:
    """Delete the person's blob rows no version references; the ids to
    unlink after the caller commits."""
    return list(await gc_blob_sizes(db, uid))


async def gc_blob_sizes(db: aiosqlite.Connection, uid: str) -> dict[str, int]:
    """``gc_blobs`` with each blob's size."""
    async with db.execute(
        "DELETE FROM file_blobs WHERE owner_uid = ?"
        " AND NOT EXISTS (SELECT 1 FROM project_file_versions v"
        "   WHERE v.owner_uid = file_blobs.owner_uid AND v.blob_id = file_blobs.id)"
        " RETURNING id, size",
        (uid,),
    ) as cursor:
        return {row[0]: int(row[1]) for row in await cursor.fetchall()}


async def release_versions(db: aiosqlite.Connection, uid: str) -> list[str]:
    """Delete the person's detached or hidden versions no attachment
    references, then ``gc_blobs``. Every path that deletes attachment rows or
    versions calls it in its own transaction; the ids are unlinked after the
    commit (``unlink_blobs``). Invariant: no unsent attachment row references
    a hidden or detached version — attach takes only visible versions of live
    entries, every hide, detach or delete drops the version's unsent rows
    first (``drop_unsent``), and every path that turns sent rows back into
    unsent ones (Undo, Stop, a failed send) drops those first
    (``turns.return_to_draft``) — so the deletes can count sent rows alone.
    Taking a turn's writes back holds no version either: a file it created
    goes through ``delete_entries`` like any delete.
    A tool's pictures (``attachments.origin`` ``tool``) are rows on its tool
    row, never unsent: every message delete deletes them first in its own
    transaction (``turns.drop_tool_pictures``: ``return_to_draft``, Undo's
    own delete), the janitor deletes any unsent one at once and the startup
    check logs and deletes any; a chat's or project's delete collects them
    by their message like any row."""
    return list(await release_version_sizes(db, uid))


async def release_version_sizes(db: aiosqlite.Connection, uid: str) -> dict[str, int]:
    """``release_versions`` with each released blob's size."""
    await db.execute(
        "DELETE FROM project_file_versions"
        " WHERE owner_uid = ? AND (entry_id IS NULL OR hidden_at IS NOT NULL)"
        " AND NOT EXISTS (SELECT 1 FROM attachments a"
        "   WHERE a.version_id = project_file_versions.id)",
        (uid,),
    )
    return await gc_blob_sizes(db, uid)


# --- store writes --------------------------------------------------------------
# The transaction bodies every writer shares — the upload route, the tool
# writes, Undo and Stop's revert — with store-level refusals the caller words
# (``routes.files`` as HTTP errors, ``bungalow.tools`` as tool results). Each
# runs in the caller's ``BEGIN IMMEDIATE`` and commits nothing.


class StoreRefused(Exception):
    """A store write refused. ``code``: ``quota`` (``used``, ``quota``,
    ``needed``), ``too_many_entries`` / ``too_many_versions`` (``scope``:
    ``project``/``person``, ``file``/``person``), ``name_taken``,
    ``kind_conflict`` (``name``: a file holds a folder's name), ``too_deep``,
    ``gone`` (the folder, file or version is no more)."""

    def __init__(self, code: str, **facts: Any) -> None:
        super().__init__(code)
        self.code = code
        self.facts = facts


async def _count(conn: aiosqlite.Connection, sql: str, *params: Any) -> int:
    async with conn.execute(sql, params) as cursor:
        return int((await cursor.fetchone())[0])


async def entry_scope(conn: aiosqlite.Connection, project_id: str) -> str:
    """Which entry cap is full: ``project`` or ``person``."""
    in_project = await _count(
        conn, "SELECT COUNT(*) FROM project_entries WHERE project_id = ?", project_id
    )
    return "project" if in_project >= ENTRIES_PER_PROJECT_MAX else "person"


async def version_scope(conn: aiosqlite.Connection, entry_id: str) -> str:
    """Which version cap is full: ``file`` or ``person``."""
    in_file = await _count(
        conn, "SELECT COUNT(*) FROM project_file_versions WHERE entry_id = ?", entry_id
    )
    return "file" if in_file >= VERSIONS_PER_FILE_MAX else "person"


async def choose_blob(
    conn: aiosqlite.Connection,
    data_dir: Path,
    *,
    uid: str,
    blob_id: str,
    sha256: str,
    size: int,
    quota: int,
    now: str,
    project_id: str | None = None,
) -> tuple[str, bool]:
    """``(blob id, deduped)``: the person's existing blob of these bytes —
    healed from the new file when its own is gone, and never refused for the
    quota — or a new row for ``blob_id``, inserted only while the quota
    holds (``quota`` otherwise). The new file must be in place already."""
    sha256 = stored_digest(project_id, sha256)
    async with conn.execute(
        "SELECT id FROM file_blobs WHERE owner_uid = ? AND sha256 = ?", (uid, sha256)
    ) as cursor:
        found = await cursor.fetchone()
    if found is not None:
        # The one filesystem call inside the transaction, and a rare one.
        if await asyncio.to_thread(heal_blob, data_dir, blob_id, found["id"]):
            logger.warning("project blob healed uid=%s blob=%s", uid, found["id"])
        return found["id"], True
    cursor = await conn.execute(
        "INSERT INTO file_blobs (id, owner_uid, sha256, size, created_at) SELECT ?, ?, ?, ?, ?"
        " WHERE (SELECT COALESCE(SUM(size), 0) FROM file_blobs WHERE owner_uid = ?) + ? <= ?",
        (blob_id, uid, sha256, size, now, uid, size, quota),
    )
    if cursor.rowcount == 0:
        raise StoreRefused("quota", used=await used_bytes(conn, uid), quota=quota, needed=size)
    return blob_id, False


async def insert_entry(
    conn: aiosqlite.Connection,
    *,
    project_id: str,
    uid: str,
    parent_id: str | None,
    name: str,
    key: str,
    kind: str,
    now: str,
    created_turn_id: str | None = None,
) -> str:
    """A new file or folder under both entry caps; its id. A model's turn
    passes ``created_turn_id``, and the entry records where the turn put it
    (``created_parent_id``, ``created_name``) — how the revert tells a file
    it may delete from one someone renamed or moved since. ``name_taken``
    when the folder has the name already, ``gone`` when the folder or
    project is no more, ``too_many_entries``."""
    entry_id = new_id()
    sealed_name = codec.seal(project_id, name)
    placed = (parent_id, sealed_name) if created_turn_id is not None else (None, None)
    try:
        cursor = await conn.execute(
            "INSERT INTO project_entries (id, project_id, owner_uid, parent_id, kind, name,"
            " name_key, created_at, updated_at, created_turn_id, created_parent_id, created_name)"
            " SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?"
            " WHERE (SELECT COUNT(*) FROM project_entries WHERE project_id = ?) < ?"
            " AND (SELECT COUNT(*) FROM project_entries WHERE owner_uid = ?) < ?",
            (
                entry_id,
                project_id,
                uid,
                parent_id,
                kind,
                sealed_name,
                stored_key(project_id, key),
                now,
                now,
                created_turn_id,
                *placed,
                project_id,
                ENTRIES_PER_PROJECT_MAX,
                uid,
                ENTRIES_PER_PERSON_MAX,
            ),
        )
    except sqlite3.IntegrityError as exc:
        if "FOREIGN KEY" in str(exc):
            raise StoreRefused("gone") from None
        if not name_clash(exc):
            raise
        raise StoreRefused("name_taken") from None
    if cursor.rowcount == 0:
        raise StoreRefused("too_many_entries", scope=await entry_scope(conn, project_id))
    return entry_id


_READER_COLUMNS = (
    "reader, reader_note, reader_rev, format, text_encoding, text_chars, pdf_pages,"
    " image_width, image_height"
)


async def insert_version(
    conn: aiosqlite.Connection,
    *,
    project_id: str,
    uid: str,
    entry_id: str,
    blob_id: str,
    size: int,
    action: str,
    reader: Reader,
    now: str,
    conversation_id: str | None = None,
    turn_id: str | None = None,
    message_id: str | None = None,
    parent_version_id: str | None = None,
    turn_base_version_id: str | None = None,
    applied_from_message_id: str | None = None,
) -> tuple[str, int]:
    """The file's next version (``MAX(number) + 1``) under both version
    caps: ``(version id, number)``. A tool write passes its provenance — the
    chat, the turn, the tool row, the version it was made from and the one
    the turn started from — and an applied proposal its tool row too
    (``applied_from_message_id``). ``too_many_versions``."""
    if action not in ACTIONS:
        raise ValueError(f"unknown version action {action!r}")
    version_id = new_id()
    async with conn.execute(
        "INSERT INTO project_file_versions (id, project_id, owner_uid, entry_id, number,"
        f" blob_id, size, action, {_READER_COLUMNS}, created_at, conversation_id, turn_id,"
        " message_id, parent_version_id, turn_base_version_id, applied_from_message_id)"
        " SELECT ?, ?, ?, ?, COALESCE((SELECT MAX(number) FROM project_file_versions"
        "   WHERE entry_id = ?), 0) + 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?"
        " WHERE (SELECT COUNT(*) FROM project_file_versions WHERE entry_id = ?) < ?"
        " AND (SELECT COUNT(*) FROM project_file_versions WHERE owner_uid = ?) < ?"
        " RETURNING number",
        (
            version_id,
            project_id,
            uid,
            entry_id,
            entry_id,
            blob_id,
            size,
            action,
            reader.reader,
            reader.reader_note,
            READER_REV,
            reader.format,
            reader.text_encoding,
            reader.text_chars,
            reader.pdf_pages,
            reader.image_width,
            reader.image_height,
            now,
            conversation_id,
            turn_id,
            message_id,
            parent_version_id,
            turn_base_version_id,
            applied_from_message_id,
            entry_id,
            VERSIONS_PER_FILE_MAX,
            uid,
            VERSIONS_PER_PERSON_MAX,
        ),
    ) as cursor:
        rows = await cursor.fetchall()
    if not rows:
        raise StoreRefused("too_many_versions", scope=await version_scope(conn, entry_id))
    return version_id, int(rows[0][0])


async def copy_version(
    conn: aiosqlite.Connection,
    *,
    source_id: str,
    action: str,
    now: str,
    conversation_id: str | None = None,
    turn_id: str | None = None,
    caps: bool = True,
) -> tuple[str, int]:
    """A new latest version of the source's file on the source's bytes —
    blob, size and every reader field copied, ``restored_from`` its number —
    so it adds no bytes: ``(version id, number)``. The revert passes
    ``caps=False``: putting a file back is never refused by the version
    caps. ``gone`` for no such version, ``too_many_versions``."""
    if action not in ACTIONS:
        raise ValueError(f"unknown version action {action!r}")
    version_id = new_id()
    capped = (
        " AND (SELECT COUNT(*) FROM project_file_versions w WHERE w.entry_id = s.entry_id) < ?"
        " AND (SELECT COUNT(*) FROM project_file_versions w WHERE w.owner_uid = s.owner_uid) < ?"
    )
    async with conn.execute(
        "INSERT INTO project_file_versions (id, project_id, owner_uid, entry_id, number,"
        f" blob_id, size, action, restored_from, {_READER_COLUMNS}, created_at,"
        " conversation_id, turn_id)"
        " SELECT ?, project_id, owner_uid, entry_id, (SELECT MAX(w.number)"
        "   FROM project_file_versions w WHERE w.entry_id = s.entry_id) + 1, blob_id, size, ?,"
        f" number, {_READER_COLUMNS}, ?, ?, ?"
        " FROM project_file_versions s WHERE s.id = ? AND s.entry_id IS NOT NULL"
        f"{capped if caps else ''} RETURNING number, entry_id",
        (
            version_id,
            action,
            now,
            conversation_id,
            turn_id,
            source_id,
            *((VERSIONS_PER_FILE_MAX, VERSIONS_PER_PERSON_MAX) if caps else ()),
        ),
    ) as cursor:
        rows = await cursor.fetchall()
    if rows:
        return version_id, int(rows[0][0])
    async with conn.execute(
        "SELECT entry_id FROM project_file_versions WHERE id = ? AND entry_id IS NOT NULL",
        (source_id,),
    ) as cursor:
        source = await cursor.fetchone()
    if source is None:
        raise StoreRefused("gone")
    raise StoreRefused("too_many_versions", scope=await version_scope(conn, source[0]))


async def make_folders(
    conn: aiosqlite.Connection,
    *,
    project_id: str,
    uid: str,
    parent_id: str | None,
    missing: Sequence[tuple[str, str]],
    now: str,
    created_turn_id: str | None = None,
) -> tuple[str | None, list[str]]:
    """The folder chain ``missing`` — ``(name, name_key)`` pairs, outermost
    first — below folder ``parent_id`` (None: the root), each level a live
    folder found by its key or else created (recording ``created_turn_id``):
    ``(the innermost folder's id, the ids created)``. ``gone`` when
    ``parent_id`` is no folder of the project, ``kind_conflict`` when a file
    holds one of the names, ``too_deep`` past ``DEPTH_MAX``,
    ``too_many_entries``."""
    depth = 0
    if parent_id is not None:
        async with conn.execute(
            "SELECT 1 FROM project_entries WHERE id = ? AND project_id = ? AND owner_uid = ?"
            " AND kind = 'folder'",
            (parent_id, project_id, uid),
        ) as cursor:
            if await cursor.fetchone() is None:
                raise StoreRefused("gone")
        depth = len(await folder_path(conn, project_id, parent_id))
    created: list[str] = []
    at = parent_id
    for name, key in missing:
        async with conn.execute(
            "SELECT id, kind FROM project_entries"
            " WHERE project_id = ? AND COALESCE(parent_id, '') = ? AND name_key = ?",
            (project_id, at or "", stored_key(project_id, key)),
        ) as cursor:
            found = await cursor.fetchone()
        depth += 1
        if found is not None:
            if found["kind"] != "folder":
                raise StoreRefused("kind_conflict", name=name)
            at = found["id"]
            continue
        if depth > DEPTH_MAX:
            raise StoreRefused("too_deep")
        at = await insert_entry(
            conn,
            project_id=project_id,
            uid=uid,
            parent_id=at,
            name=name,
            key=key,
            kind="folder",
            now=now,
            created_turn_id=created_turn_id,
        )
        created.append(at)
    return at, created


async def latest_version_row(conn: aiosqlite.Connection, entry_id: str) -> aiosqlite.Row | None:
    """The file's latest visible version, whole; None when it has none."""
    async with conn.execute(
        "SELECT * FROM project_file_versions WHERE entry_id = ? AND hidden_at IS NULL"
        " ORDER BY number DESC LIMIT 1",
        (entry_id,),
    ) as cursor:
        return await cursor.fetchone()


async def entry_path(conn: aiosqlite.Connection, project_id: str, entry_id: str) -> str | None:
    """The entry's path from the project root as it is now (stored
    spellings, ``/``-separated, a folder's without a trailing ``/``); None
    when it is no entry of the project."""
    folders = await folder_path(conn, project_id, entry_id)
    if not folders or folders[-1]["id"] != entry_id:
        return None
    return "/".join(folder["name"] for folder in folders)


async def bump_activity(
    conn: aiosqlite.Connection, project_id: str, entry_ids: Iterable[str], now: str
) -> None:
    """The entries' and the project's ``updated_at``: project activity."""
    ids = list(entry_ids)
    if ids:
        await conn.executemany(
            "UPDATE project_entries SET updated_at = ? WHERE id = ?", [(now, i) for i in ids]
        )
    await conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))


async def drop_if_rowless(conn: aiosqlite.Connection, data_dir: Path, blob_id: str) -> None:
    """Unlink the new bytes at ``blob_id`` unless a ``file_blobs`` row names
    them — checked, never assumed: a dedup, a refusal or a rollback. Call
    after the commit or the rollback; an unknown answer leaves the file to
    the janitor's grace."""
    try:
        async with conn.execute("SELECT 1 FROM file_blobs WHERE id = ?", (blob_id,)) as cursor:
            kept = await cursor.fetchone() is not None
    except Exception as exc:  # noqa: BLE001 — unknown: the janitor's grace covers it
        logger.warning("project blob %s left for the janitor (%s)", blob_id, type(exc).__name__)
        return
    if not kept:
        await asyncio.to_thread(unlink_blobs, data_dir, [blob_id])


@dataclass(slots=True)
class EntriesDeleted:
    """``delete_entries``' answer: the entries gone (subtrees included), the
    released blobs with their sizes (unlink them after the commit), and the
    unsent top-level attachment rows dropped (``[{id, filename}]``)."""

    entries: int = 0
    blobs: dict[str, int] = field(default_factory=dict)
    dropped: list[dict[str, str]] = field(default_factory=list)


async def delete_entries(
    conn: aiosqlite.Connection,
    *,
    project_id: str,
    uid: str,
    entry_ids: Sequence[str],
    now: str,
) -> EntriesDeleted:
    """Delete files and folders, each with everything under it, in the
    caller's transaction — the Files delete and the revert of a file a reply
    created alike: the unsent attachment rows on their versions first
    (``drop_unsent``), the entries (subtrees cascade; versions are
    detached), ``release_versions`` (the detached versions no attachment
    references, and the blobs nothing uses any more), the project's
    activity. Nothing at all for no ids. The caller checks ownership and
    unlinks ``blobs`` after its commit."""
    result = EntriesDeleted()
    if not entry_ids:
        return result
    result.entries = len(await subtree_ids(conn, project_id, entry_ids))
    async with conn.execute(
        f"{_subtree(len(entry_ids))} SELECT b.id, b.size FROM file_blobs b"
        " WHERE b.owner_uid = ? AND b.id IN (SELECT v.blob_id FROM project_file_versions v"
        "   WHERE v.entry_id IN (SELECT id FROM subtree))",
        (*entry_ids, project_id, project_id, uid),
    ) as cursor:
        sizes = {row[0]: int(row[1]) for row in await cursor.fetchall()}
    result.dropped = await drop_unsent(conn, project_id, entry_ids, uid)
    await conn.executemany(
        "DELETE FROM project_entries WHERE id = ? AND project_id = ?",
        [(entry_id, project_id) for entry_id in entry_ids],
    )
    result.blobs = {
        blob_id: sizes.get(blob_id, 0) for blob_id in await release_versions(conn, uid)
    }
    await conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
    return result


def write_text_blob(
    data_dir: Path,
    blob_id: str,
    data: bytes,
    *,
    deadline: float,
    cancel: threading.Event,
    project_id: str | None = None,
) -> bool:
    """A tool write's bytes, written once: ``incoming/<blob_id>.part``
    (created exclusively), fsynced, then — unless ``cancel`` is set or
    ``deadline`` (``time.monotonic``) has passed, which unlinks the part and
    answers False — renamed to the blob's path (``place_blob``) BEFORE any
    row names it. Always written, even when the person has these bytes: the
    commit dedups onto theirs (``choose_blob``, which heals a lost file from
    this one) and the caller unlinks it after (``drop_if_rowless``). The
    caller puts ``blob_id`` in ``store_live`` first. Synchronous, for the
    tool pool."""
    part = part_path(data_dir, blob_id)
    make_dirs(part.parent)
    try:
        if sealing(project_id):
            blobcrypt.write_bytes(part, project_id, data)
        else:
            fd = os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC, FILE_MODE)
            try:
                os.fchmod(fd, FILE_MODE)
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view) :]
                os.fsync(fd)
            finally:
                os.close(fd)
        if cancel.is_set() or time.monotonic() > deadline:
            part.unlink()
            return False
        place_blob(data_dir, part, blob_id)
    except BaseException:
        with contextlib.suppress(OSError):
            part.unlink()
        raise
    return True


# --- text a model writes -------------------------------------------------------
# Pure, no I/O. The model sees a file as ``read_lines`` shows it — decoded,
# BOM dropped, a \r before each \n dropped — so an edit is matched there and
# mapped back onto the stored text: bytes outside the matched spans stay
# identical, and the file keeps its encoding, its BOM's byte order and its
# majority line ending.

_BOMS = {
    ("utf-16", "be"): codecs.BOM_UTF16_BE,
    ("utf-16", "le"): codecs.BOM_UTF16_LE,
    ("utf-32", "be"): codecs.BOM_UTF32_BE,
    ("utf-32", "le"): codecs.BOM_UTF32_LE,
}


def byte_order(head: bytes, encoding: str) -> str | None:
    """``be``/``le`` from a UTF-16 or UTF-32 file's BOM (little-endian when
    it has none); None for the UTF-8 encodings."""
    if encoding == "utf-32":
        return "be" if head.startswith(codecs.BOM_UTF32_BE) else "le"
    if encoding == "utf-16":
        return "be" if head.startswith(codecs.BOM_UTF16_BE) else "le"
    return None


def _majority_eol(crlf: int, newlines: int) -> str:
    return "\r\n" if crlf > newlines - crlf else "\n"


@dataclass(frozen=True)
class TextLayout:
    """A text file's line ending (``\\r\\n`` when CRLF breaks are the
    majority) and BOM byte order."""

    eol: str
    byte_order: str | None


def text_layout(head: bytes, encoding: str) -> TextLayout:
    """``TextLayout`` from a file's first bytes alone (``HEAD_BYTES`` is
    plenty), for a rewrite of a file too large to decode whole."""
    text = codecs.getincrementaldecoder(TEXT_CODECS[encoding])("replace").decode(head)
    eol = _majority_eol(text.count("\r\n"), text.count("\n"))
    return TextLayout(eol, byte_order(head, encoding))


@dataclass(frozen=True)
class TextFile:
    """A text version decoded for an edit: ``raw`` as stored (BOM
    dropped), ``text_lf`` as the model read it (each \\r before a \\n
    dropped), ``crlf`` the offsets in ``text_lf`` of the \\n that had one,
    and the file's ``eol``, ``encoding`` and ``byte_order``."""

    raw: str
    text_lf: str
    crlf: tuple[int, ...]
    eol: str
    encoding: str
    byte_order: str | None

    def raw_offset(self, offset: int) -> int:
        """Where offset ``offset`` of ``text_lf`` falls in ``raw``: a span
        starting at a CRLF's \\n takes its \\r too."""
        return offset + bisect.bisect_left(self.crlf, offset)


def decode_for_edit(data: bytes, encoding: str) -> TextFile:
    """``data`` (a reader-``text`` version's bytes) decoded strictly with its
    codec: ``UnicodeDecodeError`` for a damaged blob, ``KeyError`` for an
    unknown encoding."""
    raw = data.decode(TEXT_CODECS[encoding])
    parts = raw.split("\r\n")
    crlf: list[int] = []
    at = 0
    for part in parts[:-1]:
        at += len(part)
        crlf.append(at)
        at += 1
    text_lf = "\n".join(parts)
    return TextFile(
        raw,
        text_lf,
        tuple(crlf),
        _majority_eol(len(crlf), text_lf.count("\n")),
        encoding,
        byte_order(data, encoding),
    )


@dataclass(frozen=True)
class EditMiss:
    """Why ``apply_edit`` changed nothing: ``empty`` (no old text), ``same``
    (old and new equal), ``none`` (no match; ``near_line``, a hint, the
    first line where it matches with runs of spaces and line breaks
    counted alike), ``many`` (more than one match, and not ``replace_all``)
    or ``too_large`` (the result would pass ``max_chars``)."""

    kind: str
    near_line: int | None = None


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n")


_SPACES = re.compile(r"\s+")


def _near_line(text_lf: str, old: str) -> int | None:
    # A plain find over both texts with runs of whitespace collapsed: linear,
    # where a pattern of the words would backtrack on repetitive text.
    target = " ".join(old.split())
    if not target:
        return None
    at = _SPACES.sub(" ", text_lf).find(target)
    if at == -1:
        return None
    shift = 0
    for run in _SPACES.finditer(text_lf):
        if run.start() - shift > at:
            break
        shift += len(run.group()) - 1
    return text_lf.count("\n", 0, at + shift) + 1


def apply_edit(
    tf: TextFile, old: str, new: str, replace_all: bool, max_chars: int | None = None
) -> tuple[str, int] | EditMiss:
    """``old`` replaced by ``new`` (each with \\r\\n read as \\n), matched in
    ``text_lf`` and applied to ``raw``, ``new``'s line breaks written as the
    file's ``eol``: ``(the new raw text, matches replaced)`` or ``EditMiss``.
    Matches don't overlap; one is required unless ``replace_all`` (the scan
    stops at a second). The result's length is reckoned as the scan goes,
    and past ``max_chars`` it is ``too_large`` before it is built: a short
    ``old`` replaced everywhere by a long ``new`` would otherwise build a
    result hundreds of times the file's size."""
    old, new = _lf(old), _lf(new)
    if not old:
        return EditMiss("empty")
    if old == new:
        return EditMiss("same")
    text = tf.text_lf
    first = text.find(old)
    if first == -1:
        return EditMiss("none", near_line=_near_line(text, old))
    if not replace_all and text.find(old, first + len(old)) != -1:
        return EditMiss("many")
    replacement = new.replace("\n", tf.eol)
    # A match takes len(old) raw characters plus a \r for each CRLF in it:
    # when the replacement is no shorter than the most that can be, the
    # length only grows, so passing max_chars midway settles it.
    grows = len(replacement) >= len(old) + old.count("\n")
    out = io.StringIO()
    size = len(tf.raw)
    kept = count = 0
    at = first
    while at != -1:
        start, end = tf.raw_offset(at), tf.raw_offset(at + len(old))
        size += len(replacement) - (end - start)
        if grows and max_chars is not None and size > max_chars:
            return EditMiss("too_large")
        out.write(tf.raw[kept:start])
        out.write(replacement)
        kept = end
        count += 1
        at = text.find(old, at + len(old)) if replace_all else -1
    if max_chars is not None and size > max_chars:
        return EditMiss("too_large")
    out.write(tf.raw[kept:])
    return out.getvalue(), count


def apply_append(tf: TextFile, text: str) -> str:
    """``text`` added at the end of ``raw``, after the file's ``eol`` when
    it is non-empty and doesn't end with a line break; ``text``'s line
    breaks written as ``eol``."""
    added = _lf(text).replace("\n", tf.eol)
    if tf.raw and not tf.raw.endswith("\n"):
        return tf.raw + tf.eol + added
    return tf.raw + added


def encode_as(text: str, encoding: str, order: str | None = None) -> bytes:
    """``text`` in a stored encoding: UTF-8 as is, ``utf-8-bom`` with its
    BOM, UTF-16 and UTF-32 with a BOM in ``order`` (``byte_order``'s answer;
    little-endian when None) — the reader requires the BOM, and the host's
    order would change every byte of a big-endian file. ``KeyError`` for an
    unknown encoding; a lone surrogate raises (``text_ok`` refuses it
    first)."""
    if encoding == "utf-8":
        return text.encode("utf-8")
    if encoding == "utf-8-bom":
        return codecs.BOM_UTF8 + text.encode("utf-8")
    order = order or "le"
    return _BOMS[(encoding, order)] + text.encode(f"{encoding}-{order}")


def text_ok(text: str) -> str | None:
    """Why ``text`` can't be a text file's content: ``surrogate`` (half of a
    pair, which can't be encoded) or ``nul`` (a NUL makes the bytes
    non-text); None when it can."""
    if has_surrogate(text):
        return "surrogate"
    if "\x00" in text:
        return "nul"
    return None


def text_reader(text: str, encoding: str = "utf-8") -> Reader:
    """A model-written version's reader fields, built directly — never
    through ``classify``, which calls text starting ``%PDF-`` a PDF."""
    return Reader("text", None, "Text", text_encoding=encoding, text_chars=len(text))


# --- taking a turn's writes back -------------------------------------------------
# Undo, Stop and every early end take a turn back (``turns.return_to_draft``),
# and so does a chat's delete for a turn left unfinished (``deletion``): its
# file changes go with it. Keyed on the plain ``turn_id``, judged by content
# and liveness — never by who wrote each version — and idempotent: what it
# took back is marked undone and what it made has no tool row, so a second
# run finds nothing left to do.

REPORT_LISTS = ("undone", "to_later", "removed", "kept", "lost", "dropped")


@dataclass
class FileChange:
    """What taking a turn back does to one file it wrote (``turn_changes``).
    ``outcome``: ``undo`` (back to the version the file had before the
    turn), ``to_later`` (back to version ``to_number``, a later change the
    turn wrote on top of), ``remove`` (the turn created it: deleted),
    ``keep`` (``why`` ``changed``: a later change, by ``by``, is current;
    ``moved``: a file the turn created, or a folder above it the turn
    created, was renamed or moved since) or
    ``lost`` (``why`` ``base_deleted``: the version from before the turn was
    deleted). ``by`` is ``{kind: "you"}`` (a proposal they applied too) or
    ``{kind: "chat", conversation_id, title}`` (both null: a deleted chat).
    ``path`` as it is now. ``writes`` are the turn's live versions of it
    and ``source`` the version a revert copies (None: the file already holds
    those bytes)."""

    file_id: str
    project_id: str
    path: str
    created: bool
    outcome: str
    why: str | None = None
    by: dict[str, Any] | None = None
    to_number: int | None = None
    writes: tuple[str, ...] = ()
    source: str | None = None

    def out(self) -> dict[str, Any]:
        """The wire shape: ``{file_id, path, created, outcome, why?, by?,
        to_number?}``."""
        shape: dict[str, Any] = {
            "file_id": self.file_id,
            "path": self.path,
            "created": self.created,
            "outcome": self.outcome,
        }
        for key in ("why", "by", "to_number"):
            if getattr(self, key) is not None:
                shape[key] = getattr(self, key)
        return shape


@dataclass
class RevertReport:
    """``revert_turn``'s answer; ``out()`` is the wire's ``files``:
    ``undone`` ``[{file_id, path}]``, ``to_later`` ``[{file_id, path,
    to_number, by}]``, ``removed`` ``[{file_id, path}]`` (files the reply
    created, deleted), ``kept`` ``[{file_id, path, why, by?}]``, ``lost``
    ``[{file_id, path, why}]`` and ``dropped`` ``[{id, filename}]`` (unsent
    attachments of a deleted file, taken out of a composer). ``folders``
    counts the empty folders it deleted and ``released`` holds the blobs to
    unlink after the commit; neither goes on the wire. False when it names
    nothing."""

    undone: list[dict[str, Any]] = field(default_factory=list)
    to_later: list[dict[str, Any]] = field(default_factory=list)
    removed: list[dict[str, Any]] = field(default_factory=list)
    kept: list[dict[str, Any]] = field(default_factory=list)
    lost: list[dict[str, Any]] = field(default_factory=list)
    dropped: list[dict[str, str]] = field(default_factory=list)
    folders: int = 0
    released: dict[str, int] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return any(getattr(self, name) for name in REPORT_LISTS)

    def out(self) -> dict[str, list[dict[str, Any]]]:
        return {name: list(getattr(self, name)) for name in REPORT_LISTS}

    def add(self, other: "RevertReport") -> None:
        for name in REPORT_LISTS:
            getattr(self, name).extend(getattr(other, name))
        self.folders += other.folders
        self.released.update(other.released)


def changes_digest(changes: Iterable[FileChange]) -> str:
    """What a confirm was worded from, to check it still holds: the first
    16 hex of the sha256 of the sorted ``file_id:outcome[:to_number]``."""
    items = sorted(
        f"{change.file_id}:{change.outcome}"
        + (f":{change.to_number}" if change.to_number is not None else "")
        for change in changes
    )
    return hashlib.sha256("\n".join(items).encode()).hexdigest()[:16]


async def _author(
    conn: aiosqlite.Connection, uid: str, version: Mapping[str, Any]
) -> dict[str, Any]:
    if version["turn_id"] is None or version["applied_from_message_id"] is not None:
        return {"kind": "you"}
    title = None
    if version["conversation_id"] is not None:
        async with conn.execute(
            "SELECT title FROM conversations WHERE id = ? AND user_uid = ?",
            (version["conversation_id"], uid),
        ) as cursor:
            row = await cursor.fetchone()
        title = row["title"] if row is not None else None
    return {"kind": "chat", "conversation_id": version["conversation_id"], "title": title}


async def _judge(
    conn: aiosqlite.Connection,
    uid: str,
    turn_id: str,
    entry: Mapping[str, Any],
    writes: Sequence[Mapping[str, Any]],
) -> FileChange | None:
    live = [write for write in writes if write["undone_at"] is None]
    latest = await latest_version_row(conn, entry["id"])
    if not live or latest is None:
        return None
    base_id = live[0]["turn_base_version_id"]
    base = None
    if base_id is not None:
        async with conn.execute(
            "SELECT id, number, blob_id, hidden_at, entry_id FROM project_file_versions"
            " WHERE id = ?",
            (base_id,),
        ) as cursor:
            base = await cursor.fetchone()
    # Every change made after the turn began is numbered above its base (above
    # its first write when the base row is gone, above 0 when it created it).
    if base is not None:
        floor = base["number"]
    else:
        floor = 0 if base_id is None else min(write["number"] for write in writes)
    path = await entry_path(conn, entry["project_id"], entry["id"]) or entry["name"]
    change = FileChange(
        entry["id"],
        entry["project_id"],
        path,
        base_id is None,
        "",
        writes=tuple(write["id"] for write in live),
    )
    # The newest foreign change: not this turn's tool write, not taken back,
    # not a revert's copy — those only carry bytes judged as bytes.
    async with conn.execute(
        "SELECT id, number, blob_id, turn_id, conversation_id, applied_from_message_id"
        " FROM project_file_versions"
        " WHERE entry_id = ? AND hidden_at IS NULL AND number > ? AND undone_at IS NULL"
        " AND action <> 'reverted' AND (turn_id IS NULL OR turn_id <> ? OR message_id IS NULL)"
        " ORDER BY number DESC LIMIT 1",
        (entry["id"], floor, turn_id),
    ) as cursor:
        foreign = await cursor.fetchone()
    if foreign is not None:
        change.by = await _author(conn, uid, foreign)
        if latest["blob_id"] == foreign["blob_id"]:
            change.outcome, change.why = "keep", "changed"
        else:
            change.outcome, change.to_number = "to_later", foreign["number"]
            change.source = foreign["id"]
    elif base_id is None:
        if await _where_made(conn, entry["project_id"], entry["id"], turn_id):
            change.outcome = "remove"
        else:
            change.outcome, change.why = "keep", "moved"
    elif base is None or base["hidden_at"] is not None or base["entry_id"] != entry["id"]:
        change.outcome, change.why = "lost", "base_deleted"
    else:
        change.outcome = "undo"
        if latest["blob_id"] != base["blob_id"]:
            change.source = base["id"]
    return change


async def turn_changes(conn: aiosqlite.Connection, uid: str, turn_id: str) -> list[FileChange]:
    """What taking turn ``turn_id`` back would do to each live file it wrote
    with a tool (``FileChange``), by path — read-only, for the Undo
    confirm's digest, the file-changes preview and the revert alike. A file
    deleted since is left out (the user removed it), and so is one whose
    writes were all taken back already."""
    async with conn.execute(
        "SELECT id, entry_id, number, turn_base_version_id, undone_at"
        " FROM project_file_versions WHERE owner_uid = ? AND turn_id = ?"
        " AND message_id IS NOT NULL AND entry_id IS NOT NULL ORDER BY entry_id, number",
        (uid, turn_id),
    ) as cursor:
        rows = await cursor.fetchall()
    by_entry: dict[str, list[Any]] = {}
    for row in rows:
        by_entry.setdefault(row["entry_id"], []).append(row)
    changes: list[FileChange] = []
    for entry_id, writes in by_entry.items():
        async with conn.execute(
            "SELECT id, project_id, name FROM project_entries"
            " WHERE id = ? AND owner_uid = ? AND kind = 'file'",
            (entry_id, uid),
        ) as cursor:
            entry = await cursor.fetchone()
        if entry is not None and (change := await _judge(conn, uid, turn_id, entry, writes)):
            changes.append(change)
    return sorted(changes, key=lambda change: (change.path, change.file_id))


async def _where_made(
    conn: aiosqlite.Connection, project_id: str, entry_id: str, turn_id: str
) -> bool:
    """Whether an entry turn ``turn_id`` created still stands where it put
    it — and so does every folder above it the same turn created: files in
    a folder the reply made that you renamed or moved are yours now."""
    async with conn.execute(
        "WITH RECURSIVE up(id, parent_id, name, made_by, made_parent, made_name, depth) AS ("
        " SELECT id, parent_id, name, created_turn_id, created_parent_id, created_name, 0"
        " FROM project_entries WHERE id = ? AND project_id = ?"
        " UNION ALL SELECT e.id, e.parent_id, e.name, e.created_turn_id, e.created_parent_id,"
        " e.created_name, up.depth + 1 FROM project_entries e JOIN up ON e.id = up.parent_id"
        " WHERE e.project_id = ? AND up.depth < ?)"
        " SELECT parent_id, name, made_parent, made_name FROM up WHERE (depth = 0 OR made_by = ?)",
        (entry_id, project_id, project_id, DEPTH_MAX, turn_id),
    ) as cursor:
        rows = await cursor.fetchall()
    # Compared here, not in SQL: an encrypted project's sealed names never compare equal.
    return all(
        row["made_parent"] == row["parent_id"] and row["made_name"] == row["name"]
        for row in rows
    )


async def _drop_empty_folders(
    conn: aiosqlite.Connection, uid: str, turn_id: str, now: str
) -> int:
    """The folders turn ``turn_id`` created that stand where it put them
    (``_where_made``), deepest first, each deleted when nothing is in it."""
    async with conn.execute(
        "SELECT id, project_id FROM project_entries WHERE owner_uid = ? AND created_turn_id = ?"
        " AND kind = 'folder'",
        (uid, turn_id),
    ) as cursor:
        rows = [
            row
            for row in await cursor.fetchall()
            if await _where_made(conn, row["project_id"], row["id"], turn_id)
        ]
    depths = {row["id"]: len(await folder_path(conn, row["project_id"], row["id"])) for row in rows}
    removed = 0
    projects: set[str] = set()
    for row in sorted(rows, key=lambda row: -depths[row["id"]]):
        cursor = await conn.execute(
            "DELETE FROM project_entries WHERE id = ? AND NOT EXISTS"
            " (SELECT 1 FROM project_entries c WHERE c.project_id = ? AND c.parent_id = ?)",
            (row["id"], row["project_id"], row["id"]),
        )
        if cursor.rowcount:
            removed += 1
            projects.add(row["project_id"])
    for project_id in projects:
        await conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
    return removed


async def revert_turn(
    conn: aiosqlite.Connection, uid: str, conversation_id: str, turn_id: str, now: str
) -> RevertReport:
    """Take turn ``turn_id``'s file changes back, in the caller's
    transaction, as ``turn_changes`` judges each file: ``undo`` and
    ``to_later`` add a ``reverted`` version copying the version to go back
    to (none when the file holds those bytes already); ``remove`` deletes
    the file through ``delete_entries``; the turn's versions of every file
    it acted on are marked undone. Then the folders the turn created are
    deleted where they stand empty. Never refused by the version caps, the
    quota or the disk: it adds no bytes. Idempotent. Entry and project
    activity are bumped (Undo is the person's own act). Logs ids and
    counts; the caller unlinks ``released`` after its commit."""
    report = RevertReport()
    changes = await turn_changes(conn, uid, turn_id)
    async with conn.execute("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)) as cur:
        chat = conversation_id if await cur.fetchone() is not None else None
    touched: dict[str, list[str]] = {}
    removing: dict[str, list[str]] = {}
    for change in changes:
        item: dict[str, Any] = {"file_id": change.file_id, "path": change.path}
        if change.outcome in ("keep", "lost"):
            extra = {"by": change.by} if change.by is not None else {}
            target = report.kept if change.outcome == "keep" else report.lost
            target.append({**item, "why": change.why, **extra})
            continue
        await conn.executemany(
            "UPDATE project_file_versions SET undone_at = ? WHERE id = ?",
            [(now, version_id) for version_id in change.writes],
        )
        if change.outcome == "remove":
            removing.setdefault(change.project_id, []).append(change.file_id)
            report.removed.append(item)
            continue
        if change.source is not None:
            await copy_version(
                conn,
                source_id=change.source,
                action="reverted",
                now=now,
                conversation_id=chat,
                turn_id=turn_id,
                caps=False,
            )
        touched.setdefault(change.project_id, []).append(change.file_id)
        if change.outcome == "undo":
            report.undone.append(item)
        else:
            report.to_later.append({**item, "to_number": change.to_number, "by": change.by})
    for project_id, entry_ids in removing.items():
        deleted = await delete_entries(
            conn, project_id=project_id, uid=uid, entry_ids=entry_ids, now=now
        )
        report.dropped.extend(deleted.dropped)
        report.released.update(deleted.blobs)
    report.folders = await _drop_empty_folders(conn, uid, turn_id, now)
    for project_id, entry_ids in touched.items():
        await bump_activity(conn, project_id, entry_ids, now)
    if report or report.folders:
        logger.info(
            "turn reverted conversation=%s turn=%s undone=%d to_later=%d removed=%d kept=%d"
            " lost=%d dropped=%d folders=%d blobs=%d",
            conversation_id,
            turn_id,
            len(report.undone),
            len(report.to_later),
            len(report.removed),
            len(report.kept),
            len(report.lost),
            len(report.dropped),
            report.folders,
            len(report.released),
        )
    return report


# --- wire shapes -------------------------------------------------------------

_VERSION_FIELDS = (
    "id",
    "number",
    "size",
    "action",
    "restored_from",
    "created_at",
    "reader",
    "reader_note",
    "format",
    "text_encoding",
    "text_chars",
    "pdf_pages",
    "image_width",
    "image_height",
)


# Who wrote a version and what it was made from, beside ``_VERSION_FIELDS``:
# select ``v.*`` plus ``VERSION_EXTRA``.
_PROVENANCE_FIELDS = ("parent_version_id", "turn_base_version_id")
VERSION_EXTRA = (
    ", (SELECT c.title FROM conversations c WHERE c.id = v.conversation_id"
    "   AND c.user_uid = v.owner_uid) AS writer_title,"
    " (SELECT c.project_number FROM conversations c WHERE c.id = v.conversation_id"
    "   AND c.user_uid = v.owner_uid) AS writer_number,"
    " (SELECT p.id FROM project_file_versions p WHERE p.entry_id = v.entry_id"
    "   AND p.hidden_at IS NULL AND p.number < v.number ORDER BY p.number DESC LIMIT 1)"
    "   AS previous_id"
)


def version_out(
    row: Mapping[str, Any] | aiosqlite.Row,
    *,
    same_as_current: bool,
    frees_bytes: int,
    chats_keeping: int | None = None,
) -> dict[str, Any]:
    """A FileVersion (``row`` is ``v.*`` plus ``VERSION_EXTRA``); History's
    rows also carry ``chats_keeping``. ``writer``: the chat whose turn wrote
    it (or took a turn back, action ``reverted``) as ``{conversation_id,
    title, number}`` — all null for a chat deleted since — or null for the
    person's own upload, Replace or Restore. ``applied``: the person
    applied it from a proposal of ``writer``'s reply. ``parent_version_id``
    and ``turn_base_version_id``: what a tool write was made from, and the
    version the file had before its turn (a diff's two ends). ``undone``:
    its turn was taken back. ``previous_id``: the nearest older visible
    version, null for the first."""
    writer = None
    if row["turn_id"] is not None:
        writer = {
            "conversation_id": row["conversation_id"],
            "title": row["writer_title"],
            "number": row["writer_number"],
        }
    out = {
        **{name: row[name] for name in _VERSION_FIELDS},
        **{name: row[name] for name in _PROVENANCE_FIELDS},
        "writer": writer,
        "applied": row["applied_from_message_id"] is not None,
        "undone": row["undone_at"] is not None,
        "previous_id": row["previous_id"],
        "same_as_current": same_as_current,
        "frees_bytes": frees_bytes,
    }
    if chats_keeping is not None:
        out["chats_keeping"] = chats_keeping
    return out


# --- the Files tab's marks ----------------------------------------------------

# A file is marked when the version that decides its content (its newest
# visible one neither taken back nor a revert's copy) is a model turn's —
# not a proposal the owner applied — written after the project's
# ``files_seen_at`` (never looked: any), or after ``:since`` when given.
_DECIDES = "{v}.hidden_at IS NULL AND {v}.undone_at IS NULL AND {v}.action <> 'reverted'"
# Projects first and ``+turn_id``: with no ANALYZE the planner otherwise
# walks every model version the person has through idx_versions_turn.
_MARKED_FILES = (
    "SELECT v.project_id, v.entry_id FROM projects p"
    " CROSS JOIN project_file_versions v ON v.project_id = p.id AND v.owner_uid = p.owner_uid"
    " WHERE p.owner_uid = :uid AND +v.turn_id IS NOT NULL AND v.entry_id IS NOT NULL"
    " AND v.applied_from_message_id IS NULL"
    f" AND {_DECIDES.format(v='v')}"
    " AND v.created_at > COALESCE(:since, p.files_seen_at, '')"
    " AND NOT EXISTS (SELECT 1 FROM project_file_versions w WHERE w.entry_id = v.entry_id"
    f"   AND w.number > v.number AND {_DECIDES.format(v='w')})"
)


def iso_stamp(raw: str) -> str:
    """An ISO 8601 time with an offset as the stamps are stored (UTC,
    microseconds), so it compares with them as text; ValueError if not."""
    try:
        when = datetime.fromisoformat(raw)
        if when.tzinfo is None:
            raise ValueError("no offset")
        return when.astimezone(UTC).isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        raise ValueError("expected an ISO 8601 time with an offset") from None


async def changed_unseen(
    db: aiosqlite.Connection, project_id: str, uid: str, since: str | None = None
) -> set[str]:
    """The project's marked files and every folder above one; ``since``
    (an ``iso_stamp``) stands in for its ``files_seen_at``."""
    async with db.execute(
        f"WITH RECURSIVE marked(project_id, entry_id) AS ({_MARKED_FILES} AND p.id = :project),"
        " up(id) AS (SELECT entry_id FROM marked"
        " UNION SELECT e.parent_id FROM project_entries e JOIN up ON e.id = up.id"
        " WHERE e.project_id = :project AND e.parent_id IS NOT NULL)"
        " SELECT id FROM up",
        {"uid": uid, "project": project_id, "since": since},
    ) as cursor:
        return {row[0] for row in await cursor.fetchall()}


async def changed_unseen_counts(
    db: aiosqlite.Connection, uid: str, project_id: str | None = None
) -> dict[str, int]:
    """Marked files per project of ``uid`` (or of the one project)."""
    only = " AND p.id = :project" if project_id is not None else ""
    async with db.execute(
        f"SELECT project_id, COUNT(*) FROM ({_MARKED_FILES}{only}) GROUP BY project_id",
        {"uid": uid, "project": project_id, "since": None},
    ) as cursor:
        return {row[0]: int(row[1]) for row in await cursor.fetchall()}


async def seen_upto(db: aiosqlite.Connection, project_id: str, uid: str) -> str | None:
    """The newest committed model version's stamp. A step stamps its
    versions under its write lock, so one committed after this read is
    stamped later: a listing read after it covers everything up to it."""
    async with db.execute(
        "SELECT MAX(created_at) FROM project_file_versions"
        " WHERE project_id = ? AND owner_uid = ? AND +turn_id IS NOT NULL"
        " AND applied_from_message_id IS NULL",
        (project_id, uid),
    ) as cursor:
        row = await cursor.fetchone()
    return row[0] if row is not None else None


async def entries_out(
    db: aiosqlite.Connection, rows: Sequence[aiosqlite.Row], since: str | None = None
) -> list[dict[str, Any]]:
    """FileEntry and FolderEntry shapes for ``rows`` (entries of one
    project), in order: a file with its visible version count and latest
    version, a folder with its child count; ``changed_unseen`` on each: the
    file, or a file below the folder, is marked (``since`` as in
    ``changed_unseen``)."""
    files = [row["id"] for row in rows if row["kind"] == "file"]
    folders = [row["id"] for row in rows if row["kind"] == "folder"]
    marked = (
        await changed_unseen(db, rows[0]["project_id"], rows[0]["owner_uid"], since)
        if rows
        else set()
    )
    latest: dict[str, aiosqlite.Row] = {}
    if files:
        marks = ",".join("?" * len(files))
        async with db.execute(
            "SELECT v.*, (SELECT COUNT(*) FROM project_file_versions c"
            "   WHERE c.entry_id = v.entry_id AND c.hidden_at IS NULL) AS version_count"
            f"{VERSION_EXTRA} FROM project_file_versions v WHERE v.entry_id IN ({marks})"
            " AND v.hidden_at IS NULL AND v.number = (SELECT MAX(w.number)"
            "   FROM project_file_versions w WHERE w.entry_id = v.entry_id"
            "   AND w.hidden_at IS NULL)",
            files,
        ) as cursor:
            latest = {row["entry_id"]: row for row in await cursor.fetchall()}
    children: dict[str, int] = {}
    if folders:
        marks = ",".join("?" * len(folders))
        async with db.execute(
            "SELECT parent_id, COUNT(*) FROM project_entries"
            f" WHERE project_id = ? AND parent_id IN ({marks}) GROUP BY parent_id",
            (rows[0]["project_id"], *folders),
        ) as cursor:
            children = {row[0]: int(row[1]) for row in await cursor.fetchall()}
    out: list[dict[str, Any]] = []
    for row in rows:
        base = {
            "id": row["id"],
            "kind": row["kind"],
            "name": row["name"],
            "parent_id": row["parent_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "changed_unseen": row["id"] in marked,
        }
        if row["kind"] == "folder":
            out.append({**base, "child_count": children.get(row["id"], 0)})
            continue
        version = latest.get(row["id"])
        out.append(
            {
                **base,
                "size": version["size"] if version is not None else 0,
                "version_count": version["version_count"] if version is not None else 0,
                "latest": (
                    version_out(version, same_as_current=True, frees_bytes=0)
                    if version is not None
                    else None
                ),
            }
        )
    return out


async def entry_out(db: aiosqlite.Connection, row: aiosqlite.Row) -> dict[str, Any]:
    return (await entries_out(db, [row]))[0]


# --- tree queries ------------------------------------------------------------


async def folder_path(
    db: aiosqlite.Connection, project_id: str, folder_id: str | None
) -> list[dict[str, str]]:
    """``[{id, name}]`` from the project root down to ``folder_id``
    inclusive; empty for the root. Its length is the folder's depth."""
    if folder_id is None:
        return []
    async with db.execute(
        "WITH RECURSIVE up(id, name, parent_id, depth) AS ("
        " SELECT id, name, parent_id, 0 FROM project_entries WHERE id = ? AND project_id = ?"
        " UNION ALL SELECT e.id, e.name, e.parent_id, up.depth + 1 FROM project_entries e"
        " JOIN up ON e.id = up.parent_id WHERE e.project_id = ? AND up.depth < ?)"
        " SELECT id, name FROM up ORDER BY depth DESC",
        (folder_id, project_id, project_id, DEPTH_MAX),
    ) as cursor:
        return [{"id": row["id"], "name": row["name"]} for row in await cursor.fetchall()]


def _subtree(count: int) -> str:
    """The entries with these ``count`` ids and everything under them, once
    each; UNION (not ALL) so overlaps count once and a cycle, which no code
    path can make, still ends. Parameters: the ids, then the project twice."""
    return (
        "WITH RECURSIVE subtree(id, kind) AS ("
        f" SELECT id, kind FROM project_entries WHERE id IN ({','.join('?' * count)})"
        " AND project_id = ?"
        " UNION SELECT e.id, e.kind FROM project_entries e JOIN subtree s ON e.parent_id = s.id"
        " WHERE e.project_id = ?)"
    )


async def subtree_ids(
    db: aiosqlite.Connection, project_id: str, entry_ids: Sequence[str]
) -> list[str]:
    async with db.execute(
        f"{_subtree(len(entry_ids))} SELECT id FROM subtree", (*entry_ids, project_id, project_id)
    ) as cursor:
        return [row[0] for row in await cursor.fetchall()]


async def drop_unsent(
    db: aiosqlite.Connection, project_id: str, entry_ids: Sequence[str], uid: str
) -> list[dict[str, str]]:
    """Delete the person's attachment rows not sent yet (a composer's, or
    an Undo's) that reference a version of the entries or anything under
    them — pages go with their document, sharing its version. A delete runs
    this first, so only what chats were sent keeps a version. Returns the
    top-level rows dropped, ``[{id, filename}]``."""
    async with db.execute(
        f"{_subtree(len(entry_ids))} DELETE FROM attachments WHERE user_uid = ?"
        " AND message_id IS NULL AND version_id IN (SELECT v.id FROM project_file_versions v"
        " WHERE v.entry_id IN (SELECT id FROM subtree))"
        " RETURNING id, filename, source_id",
        (*entry_ids, project_id, project_id, uid),
    ) as cursor:
        rows = await cursor.fetchall()
    return [
        {"id": row["id"], "filename": row["filename"]} for row in rows if row["source_id"] is None
    ]


async def subtree_summary(
    db: aiosqlite.Connection, project_id: str, entry_ids: Sequence[str], uid: str
) -> dict[str, int]:
    """What deleting the entries removes, over the union of their subtrees:
    the files and folders (themselves included), their visible versions,
    the bytes freed — distinct blobs that only the union's versions no
    sent attachment references use — and the chats whose attachments keep
    a version of them (those versions are detached, not deleted). Unsent
    rows don't keep anything: the delete removes them first
    (``drop_unsent``)."""
    async with db.execute(
        f"{_subtree(len(entry_ids))},"
        " doomed AS (SELECT v.id, v.blob_id FROM project_file_versions v"
        "   WHERE v.entry_id IN (SELECT id FROM subtree)"
        "   AND NOT EXISTS (SELECT 1 FROM attachments a"
        "     WHERE a.version_id = v.id AND a.message_id IS NOT NULL))"
        " SELECT (SELECT COUNT(*) FROM subtree WHERE kind = 'file'),"
        " (SELECT COUNT(*) FROM subtree WHERE kind = 'folder'),"
        " (SELECT COUNT(*) FROM project_file_versions v"
        "   WHERE v.entry_id IN (SELECT id FROM subtree) AND v.hidden_at IS NULL),"
        " (SELECT COALESCE(SUM(b.size), 0) FROM file_blobs b"
        "   WHERE b.owner_uid = ? AND b.id IN (SELECT blob_id FROM doomed)"
        "   AND NOT EXISTS (SELECT 1 FROM project_file_versions w"
        "     WHERE w.owner_uid = b.owner_uid AND w.blob_id = b.id"
        "     AND w.id NOT IN (SELECT id FROM doomed))),"
        " (SELECT COUNT(DISTINCT m.conversation_id) FROM attachments a"
        "   JOIN messages m ON m.id = a.message_id WHERE a.version_id IN"
        "   (SELECT v.id FROM project_file_versions v"
        "     WHERE v.entry_id IN (SELECT id FROM subtree)))",
        (*entry_ids, project_id, project_id, uid),
    ) as cursor:
        row = await cursor.fetchone()
    files, folders, versions, freed, chats = (int(value) for value in row)
    return {
        "files": files,
        "folders": folders,
        "versions": versions,
        "bytes_freed": freed,
        "chats_keeping": chats,
    }


async def older_versions_summary(
    db: aiosqlite.Connection, entry_id: str, number: int, uid: str
) -> dict[str, int]:
    """What deleting the file's visible versions numbered below ``number``
    removes: how many, their distinct bytes, the bytes freed — distinct
    blobs that only those of them no sent attachment references use,
    against every other version the person has — and the chats keeping one
    (those are hidden, not deleted). ``bytes`` 0 tells empty versions from
    ones whose bytes are kept elsewhere."""
    async with db.execute(
        "WITH older AS (SELECT id, blob_id FROM project_file_versions"
        "   WHERE entry_id = ? AND hidden_at IS NULL AND number < ?),"
        " doomed AS (SELECT id, blob_id FROM older o"
        "   WHERE NOT EXISTS (SELECT 1 FROM attachments a"
        "     WHERE a.version_id = o.id AND a.message_id IS NOT NULL))"
        " SELECT (SELECT COUNT(*) FROM older),"
        " (SELECT COALESCE(SUM(b.size), 0) FROM file_blobs b"
        "   WHERE b.owner_uid = ? AND b.id IN (SELECT blob_id FROM older)),"
        " (SELECT COALESCE(SUM(b.size), 0) FROM file_blobs b"
        "   WHERE b.owner_uid = ? AND b.id IN (SELECT blob_id FROM doomed)"
        "   AND NOT EXISTS (SELECT 1 FROM project_file_versions w"
        "     WHERE w.owner_uid = b.owner_uid AND w.blob_id = b.id"
        "     AND w.id NOT IN (SELECT id FROM doomed))),"
        " (SELECT COUNT(DISTINCT m.conversation_id) FROM attachments a"
        "   JOIN messages m ON m.id = a.message_id"
        "   WHERE a.version_id IN (SELECT id FROM older))",
        (entry_id, number, uid, uid),
    ) as cursor:
        row = await cursor.fetchone()
    versions, size, freed, chats = (int(value) for value in row)
    return {"versions": versions, "bytes": size, "bytes_freed": freed, "chats_keeping": chats}


async def project_summary(
    db: aiosqlite.Connection, project_id: str, uid: str
) -> dict[str, int]:
    """What deleting the project removes: its chats, files, folders and
    visible versions, and the distinct bytes no version outside it uses."""
    async with db.execute(
        "SELECT (SELECT COUNT(*) FROM conversations WHERE project_id = ?),"
        " (SELECT COUNT(*) FROM project_entries WHERE project_id = ? AND kind = 'file'),"
        " (SELECT COUNT(*) FROM project_entries WHERE project_id = ? AND kind = 'folder'),"
        " (SELECT COUNT(*) FROM project_file_versions WHERE project_id = ?"
        "   AND entry_id IS NOT NULL AND hidden_at IS NULL),"
        " (SELECT COALESCE(SUM(b.size), 0) FROM file_blobs b WHERE b.owner_uid = ?"
        "   AND EXISTS (SELECT 1 FROM project_file_versions v"
        "     WHERE v.owner_uid = b.owner_uid AND v.blob_id = b.id AND v.project_id = ?)"
        "   AND NOT EXISTS (SELECT 1 FROM project_file_versions w"
        "     WHERE w.owner_uid = b.owner_uid AND w.blob_id = b.id AND w.project_id <> ?))",
        (project_id, project_id, project_id, project_id, uid, project_id, project_id),
    ) as cursor:
        row = await cursor.fetchone()
    chats, files, folders, versions, freed = (int(value) for value in row)
    return {
        "chats": chats,
        "files": files,
        "folders": folders,
        "versions": versions,
        "bytes_freed": freed,
    }


# --- previews ----------------------------------------------------------------
# Derived copies under cache/previews/<blob_id>/ (never backed up), keyed by
# blob — identical bytes share one, and blobs are per user. Written to a
# .tmp- scratch name and renamed into place; synchronous, for a thread.


def read_text_preview(
    path: Path, encoding: str | None, project_id: str | None = None
) -> tuple[str, bool]:
    """The first ``TEXT_PREVIEW_MAX_BYTES`` decoded with the version's codec,
    cut on a character boundary: ``(text, truncated)``."""
    with open_blob(path, project_id) as handle:
        data = handle.read(TEXT_PREVIEW_MAX_BYTES + 1)
    decoder = codecs.getincrementaldecoder(TEXT_CODECS[encoding or "utf-8"])("strict")
    if len(data) > TEXT_PREVIEW_MAX_BYTES:
        return decoder.decode(data[:TEXT_PREVIEW_MAX_BYTES], final=False), True
    return decoder.decode(data, final=True), False


def read_text(path: Path, encoding: str | None, project_id: str | None = None) -> str:
    """The whole blob decoded with its version's codec, strictly (the
    codecs drop a BOM). ``KeyError`` for an encoding no reader writes,
    ``UnicodeDecodeError`` for bytes that don't decode. Synchronous."""
    codec = TEXT_CODECS[encoding or ""]
    with open_blob(path, project_id) as handle:
        return handle.read().decode(codec)


TEXT_CHUNK_BYTES = 64 * 1024


def iter_utf8(path: Path, encoding: str, project_id: str | None = None) -> Iterator[bytes]:
    """The blob's text as UTF-8, chunk by chunk (never held whole): UTF-8
    as stored, UTF-8 with a BOM from past it, UTF-16 and UTF-32 decoded
    incrementally and re-encoded. ``KeyError`` for an unknown encoding,
    raised before the first chunk. Synchronous, for a thread."""
    codec = TEXT_CODECS[encoding]
    skip = len(codecs.BOM_UTF8) if encoding == "utf-8-bom" else 0
    decoder = (
        None if encoding in ("utf-8", "utf-8-bom") else codecs.getincrementaldecoder(codec)()
    )

    def chunks() -> Iterator[bytes]:
        with open_blob(path, project_id) as handle:
            handle.seek(skip)
            while data := handle.read(TEXT_CHUNK_BYTES):
                if decoder is None:
                    yield data
                elif text := decoder.decode(data):
                    yield text.encode("utf-8")
            if decoder is not None and (tail := decoder.decode(b"", final=True)):
                yield tail.encode("utf-8")

    return chunks()


# --- paths, reads and writes for the file tools -------------------------------
# What ``bungalow.tools`` reads and writes through: store functions with no
# tool wording. Paths resolve through the database only — one statement per
# walk, scoped by project AND owner — and text is read line by line from the
# blob, never whole. The reads write nothing; a write computes its bytes here
# (the text helpers, ``write_text_blob``) and its rows go in with its step
# (``choose_blob``, ``make_folders``, ``insert_entry``, ``insert_version``).

PATH_SEGMENTS_MAX = DEPTH_MAX + 1
PATH_MAX_CHARS = PATH_SEGMENTS_MAX * NAME_MAX_CHARS + DEPTH_MAX
# A read's total line count is counted on past its window only this far.
LINE_COUNT_TAIL_BYTES = 16 * MIB
# A search holds at most this much of one line; a longer line is searched in
# windows overlapping by the phrase's length.
SEARCH_LINE_BYTES = MIB
_VERSION_READ = (
    "v.id AS v_id, v.number, v.blob_id, v.size, v.reader, v.reader_note, v.format,"
    " v.text_encoding, v.text_chars, v.pdf_pages, v.image_width, v.image_height"
)
# A file's latest visible version: served by idx_versions_number.
_LATEST_VERSION = (
    " LEFT JOIN project_file_versions v ON e.kind = 'file' AND v.id = ("
    "SELECT w.id FROM project_file_versions w"
    " WHERE w.entry_id = e.id AND w.hidden_at IS NULL ORDER BY w.number DESC LIMIT 1)"
)


@dataclass(frozen=True)
class TreeEntry:
    """A file or folder with its path from the project root (stored
    spellings; a folder's ends with ``/``) and, for a file, its latest
    visible version's fields (None when it has none)."""

    id: str
    parent_id: str | None
    kind: str
    name: str
    name_key: str
    path: str
    version: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class Resolved:
    """``resolve_path``'s answer. ``problem`` None: ``entry`` is what the
    path names, None for the project root. Otherwise why not: ``not_text``,
    ``too_long``, ``bad_character``, ``goes_up``, ``invalid_name``
    (``reason`` a ``NAME_MESSAGES`` key, ``segment`` as given), ``too_deep``,
    ``root`` (a file was wanted), ``not_found`` (``found`` the deepest
    prefix that resolved, ``segment`` the first name that didn't),
    ``through_file`` (``found`` the file a later segment went through),
    ``is_folder`` / ``is_file`` (``entry`` is the other kind)."""

    problem: str | None
    entry: TreeEntry | None = None
    found: str = ""
    segment: str = ""
    reason: str = ""


async def resolve_path(
    db: aiosqlite.Connection, project_id: str, uid: str, raw: object, *, want: str
) -> Resolved:
    """A path a model gave, resolved against the owner's project: one leading
    ``/`` or ``./`` and surrounding whitespace dropped, ``""``, ``/`` and
    ``.`` the root, a trailing ``/`` asking for a folder, empty segments
    skipped, ``..`` refused; each segment matched by the store's own rule
    (``clean_name`` then ``name_key``). ``want`` is ``file``, ``folder`` or
    ``any``. The walk reads every candidate in ONE statement, so a rename or
    a move landing meanwhile can't yield a path that never existed."""
    cleaned = _path_names(raw)
    if isinstance(cleaned, Resolved):
        return cleaned
    if cleaned is None:
        return Resolved("root") if want == "file" else Resolved(None)
    names, keys, folder_asked = cleaned
    by_place = await _path_rows(db, project_id, uid, keys)
    parent: str | None = None
    path = ""
    row: Any = None
    for depth, (name, key) in enumerate(zip(names, keys, strict=True)):
        row = by_place.get((parent, key))
        if row is None:
            return Resolved("not_found", found=path, segment=name)
        if depth < len(keys) - 1 and row["kind"] == "file":
            return Resolved("through_file", found=path + row["name"])
        path += row["name"] + ("/" if row["kind"] == "folder" else "")
        parent = row["id"]
    entry = TreeEntry(
        row["id"], row["parent_id"], row["kind"], row["name"], row_key(project_id, row), path
    )
    if entry.kind == "folder" and want == "file":
        return Resolved("is_folder", entry=entry)
    if entry.kind == "file" and (want == "folder" or folder_asked):
        return Resolved("is_file", entry=entry)
    return Resolved(None, entry=entry)


def _path_names(raw: object) -> Resolved | tuple[list[str], list[str], bool] | None:
    """A model's path cleaned the store's way: ``(names, keys, a trailing
    / asked for a folder)``, None for the root, or the ``Resolved`` problem."""
    if not isinstance(raw, str):
        return Resolved("not_text")
    if len(raw) > PATH_MAX_CHARS:
        return Resolved("too_long")
    if has_surrogate(raw):
        return Resolved("bad_character")
    text = raw.strip()
    if text.startswith("./"):
        text = text[2:]
    elif text.startswith("/"):
        text = text[1:]
    if text in ("", "/", "."):
        return None
    folder_asked = text.endswith("/")
    segments = [segment for segment in text.split("/") if segment]
    if not segments:  # slashes only
        return None
    if any(segment.strip() == ".." for segment in segments):
        return Resolved("goes_up")
    if len(segments) > PATH_SEGMENTS_MAX:
        return Resolved("too_deep")
    names: list[str] = []
    keys: list[str] = []
    for segment in segments:
        try:
            name = clean_name(segment)
            keys.append(name_key(name))
        except InvalidName as exc:
            return Resolved("invalid_name", segment=segment, reason=exc.reason)
        names.append(name)
    return names, keys, folder_asked


async def _path_rows(
    db: aiosqlite.Connection, project_id: str, uid: str, keys: Sequence[str]
) -> dict[tuple[str | None, str], Any]:
    """Every entry of the owner's project with one of ``keys``, by
    ``(parent_id, name_key)``: a path's walk in ONE statement."""
    plain_of = {stored_key(project_id, key): key for key in set(keys)}
    distinct = sorted(plain_of)
    placeholders = ",".join("?" * len(distinct))
    async with db.execute(
        "SELECT id, parent_id, kind, name, name_key FROM project_entries"
        f" WHERE project_id = ? AND owner_uid = ? AND name_key IN ({placeholders})",
        (project_id, uid, *distinct),
    ) as cursor:
        rows = await cursor.fetchall()
    return {(row["parent_id"], plain_of[row["name_key"]]): row for row in rows}


@dataclass(frozen=True)
class WriteTarget:
    """``resolve_for_write``'s answer for a path a file can be written at.
    An existing file: ``entry_id`` and ``latest``, its latest visible
    version's fields (``latest_versions``' shape; None when it has none). A
    new one: ``parent_id``, the deepest folder that exists (None: the root),
    and ``missing``, the folders to make below it, outermost first, as
    ``(name, name_key)``. ``name``/``key`` are the file's, and ``path`` its
    stored spelling (the names after ``clean_name``, existing ones as
    stored), which may differ from what the model gave."""

    path: str
    name: str
    key: str
    entry_id: str | None = None
    latest: Mapping[str, Any] | None = None
    parent_id: str | None = None
    missing: tuple[tuple[str, str], ...] = ()

    @property
    def existing(self) -> bool:
        return self.entry_id is not None


async def resolve_for_write(
    db: aiosqlite.Connection, project_id: str, uid: str, raw: object
) -> WriteTarget | Resolved:
    """Where a write to the path a model gave would land, by
    ``resolve_path``'s rules (the same cleaning, ``..`` refused, the same
    bounds, ONE statement): a ``WriteTarget`` — an existing file, or a new
    one with the folders it needs — or a ``Resolved`` problem: ``resolve_path``'s
    path problems, ``root``, ``through_file`` (``found`` the file a later
    segment went through), ``is_folder`` (the name is a folder's, ``entry``
    it; or the path ends in ``/``) or ``too_deep``."""
    cleaned = _path_names(raw)
    if isinstance(cleaned, Resolved):
        return cleaned
    if cleaned is None:
        return Resolved("root")
    names, keys, folder_asked = cleaned
    by_place = await _path_rows(db, project_id, uid, keys)
    parent: str | None = None
    path = ""
    for depth, key in enumerate(keys[:-1]):
        row = by_place.get((parent, key))
        if row is None:
            if folder_asked:
                return Resolved("is_folder")
            return WriteTarget(
                path=path + "/".join(names[depth:]),
                name=names[-1],
                key=keys[-1],
                parent_id=parent,
                missing=tuple(zip(names[depth:-1], keys[depth:-1], strict=True)),
            )
        if row["kind"] == "file":
            return Resolved("through_file", found=path + row["name"])
        path += row["name"] + "/"
        parent = row["id"]
    row = by_place.get((parent, keys[-1]))
    if row is not None and row["kind"] == "folder":
        name, where = row["name"], f"{path}{row['name']}/"
        key = row_key(project_id, row)
        folder = TreeEntry(row["id"], row["parent_id"], "folder", name, key, where)
        return Resolved("is_folder", entry=folder)
    if folder_asked:
        return Resolved("is_folder")
    if row is None:
        return WriteTarget(path=path + names[-1], name=names[-1], key=keys[-1], parent_id=parent)
    latest = await latest_versions(db, project_id, uid, [row["id"]])
    return WriteTarget(
        path=path + row["name"],
        name=row["name"],
        key=keys[-1],
        entry_id=row["id"],
        latest=latest.get(row["id"]),
        parent_id=parent,
    )


def _version_fields(row: Mapping[str, Any]) -> dict[str, Any] | None:
    if row["v_id"] is None:
        return None
    return {
        "id": row["v_id"],
        **{
            key: row[key]
            for key in (
                "number",
                "blob_id",
                "size",
                "reader",
                "reader_note",
                "format",
                "text_encoding",
                "text_chars",
                "pdf_pages",
                "image_width",
                "image_height",
            )
        },
    }


async def latest_versions(
    db: aiosqlite.Connection,
    project_id: str,
    uid: str,
    entry_ids: Sequence[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Each live file's latest visible version (``MAX(number)`` among its
    versions not hidden), keyed by entry id — of ``entry_ids``, or of the
    whole project. Detached versions have no entry and are never found."""
    if entry_ids is not None and not entry_ids:
        return {}
    sql = (
        f"SELECT e.id AS entry_id, {_VERSION_READ} FROM project_entries e{_LATEST_VERSION}"
        " WHERE e.project_id = ? AND e.owner_uid = ? AND e.kind = 'file'"
    )
    params: list[Any] = [project_id, uid]
    if entry_ids is not None:
        sql += f" AND e.id IN ({','.join('?' * len(entry_ids))})"
        params.extend(entry_ids)
    async with db.execute(sql, params) as cursor:
        rows = await cursor.fetchall()
    return {
        row["entry_id"]: fields for row in rows if (fields := _version_fields(row)) is not None
    }


async def project_tree(db: aiosqlite.Connection, project_id: str, uid: str) -> list[TreeEntry]:
    """Every entry of the owner's project (at most ``ENTRIES_PER_PROJECT_MAX``)
    with its path and a file's latest visible version, in one query."""
    async with db.execute(
        f"SELECT e.id, e.parent_id, e.kind, e.name, e.name_key, {_VERSION_READ}"
        f" FROM project_entries e{_LATEST_VERSION}"
        " WHERE e.project_id = ? AND e.owner_uid = ?",
        (project_id, uid),
    ) as cursor:
        rows = await cursor.fetchall()
    by_id = {row["id"]: row for row in rows}
    paths: dict[str, str] = {}

    def path_of(entry_id: str) -> str:
        chain: list[Any] = []
        current = by_id.get(entry_id)
        while current is not None and current["id"] not in paths and len(chain) <= DEPTH_MAX:
            chain.append(current)
            current = by_id.get(current["parent_id"]) if current["parent_id"] else None
        prefix = paths.get(current["id"], "") if current is not None else ""
        for item in reversed(chain):
            prefix += item["name"] + ("/" if item["kind"] == "folder" else "")
            paths[item["id"]] = prefix
        return paths.get(entry_id, "")

    return [
        TreeEntry(
            row["id"],
            row["parent_id"],
            row["kind"],
            row["name"],
            row_key(project_id, row),
            path_of(row["id"]),
            _version_fields(row),
        )
        for row in rows
    ]


def listing_order(entries: Sequence[TreeEntry], under: str | None) -> list[tuple[TreeEntry, int]]:
    """The entries below folder ``under`` (None: the root) depth-first,
    folders before files, each level by ``name_key`` — the Files tab's order
    — with each one's depth below ``under`` (0 for its children)."""
    children: dict[str | None, list[TreeEntry]] = {}
    for entry in entries:
        children.setdefault(entry.parent_id, []).append(entry)
    for items in children.values():
        items.sort(key=lambda entry: (entry.kind != "folder", entry.name_key, entry.name))
    out: list[tuple[TreeEntry, int]] = []
    stack = [(entry, 0) for entry in reversed(children.get(under, []))]
    while stack:
        entry, depth = stack.pop()
        out.append((entry, depth))
        if entry.kind == "folder" and depth < DEPTH_MAX:
            stack.extend((child, depth + 1) for child in reversed(children.get(entry.id, [])))
    return out


class ReadStopped(Exception):
    """A read or search stopped early: ``reason`` is ``deadline`` or
    ``cancelled``; ``line`` the line reached and ``scanned`` the bytes read."""

    def __init__(self, reason: str, line: int = 0, scanned: int = 0) -> None:
        super().__init__(reason)
        self.reason = reason
        self.line = line
        self.scanned = scanned


def _check_stop(
    cancel: threading.Event, deadline: float, line: int = 0, scanned: int = 0
) -> None:
    if cancel.is_set():
        raise ReadStopped("cancelled", line, scanned)
    if time.monotonic() > deadline:
        raise ReadStopped("deadline", line, scanned)


def _tokens(narrow: int, whole: int) -> int:
    return -(-narrow // 4) + whole


@dataclass(frozen=True)
class LineWindow:
    """``read_lines``' answer: ``lines`` from line ``first`` on. ``eof``:
    nothing follows the last line. ``line_cut``: the last line was longer
    than the budget and only its start is here; ``budget_cut``: lines that
    follow were left out to stay within it. ``total_lines`` when known."""

    lines: tuple[str, ...]
    first: int
    eof: bool
    line_cut: bool
    budget_cut: bool
    total_lines: int | None
    scanned_bytes: int

    @property
    def last(self) -> int:
        return self.first + len(self.lines) - 1

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def _line_count(newlines: int, ends_with_newline: bool, nonempty: bool) -> int:
    return newlines + (1 if nonempty and not ends_with_newline else 0)


def read_lines(
    path: Path,
    encoding: str,
    first: int,
    count: int,
    *,
    max_chars: int,
    max_tokens: int,
    deadline: float,
    cancel: threading.Event,
    project_id: str | None = None,
) -> LineWindow:
    """Up to ``count`` lines of the blob from line ``first`` (the first line
    is 1), within ``max_chars`` characters and ``max_tokens`` tokens by
    ``upstream.result_tokens``' rule, the lines joined by ``\\n``. Lines end
    at ``\\n`` only, a ``\\r`` before it dropped; the UTF-8 chunks of
    ``iter_utf8`` are split on raw bytes, so nothing before the window is
    decoded or held — skipping counts newlines chunk by chunk, and a line
    of hundreds of MB before the window costs one chunk. The window is
    decoded strictly (``UnicodeDecodeError``: a damaged blob). The total is
    known when the window reaches the end, or counted on through at most
    ``LINE_COUNT_TAIL_BYTES`` past it. ``deadline`` (``time.monotonic``) and
    ``cancel`` are checked per chunk: ``ReadStopped``. Synchronous, for the
    tool pool; ``FileNotFoundError`` for a blob gone."""
    chunks = iter_utf8(path, encoding, project_id)
    scanned = 0
    line = 1
    ended_newline = True
    nonempty = False

    def next_chunk() -> bytes | None:
        nonlocal scanned
        _check_stop(cancel, deadline, line, scanned)
        data = next(chunks, None)
        if data is not None:
            scanned += len(data)
        return data

    rest: bytes | None = None
    while line < first:
        data = next_chunk()
        if data is None:
            total = _line_count(line - 1, ended_newline, nonempty)
            return LineWindow((), first, True, False, False, total, scanned)
        if not data:
            continue
        nonempty = True
        ended_newline = data.endswith(b"\n")
        newlines = data.count(b"\n")
        if line + newlines < first:
            line += newlines
            continue
        position = -1
        for _ in range(first - line):
            position = data.index(b"\n", position + 1)
        line = first
        rest = data[position + 1 :]

    lines: list[str] = []
    chars = narrow = whole = 0
    byte_cap = 4 * max_chars + 4
    line_cut = budget_cut = False

    def take(text: str) -> bool:
        """Add a whole line when it fits; False when it doesn't (the first
        line of the window is then cut to what fits)."""
        nonlocal chars, narrow, whole, line_cut, budget_cut
        join = 1 if lines else 0
        size, heavy = len(text), upstream.whole_chars(text)
        if (
            chars + join + size <= max_chars
            and _tokens(narrow + join + size - heavy, whole + heavy) <= max_tokens
        ):
            lines.append(text)
            chars += join + size
            narrow += join + size - heavy
            whole += heavy
            return True
        if lines:
            budget_cut = True
            return False
        kept_narrow = kept_whole = 0
        end = 0
        for end, ch in enumerate(text):
            step_narrow, step_whole = (0, 1) if upstream.is_whole(ch) else (1, 0)
            if end + 1 > max_chars or (
                _tokens(kept_narrow + step_narrow, kept_whole + step_whole) > max_tokens
            ):
                break
            kept_narrow += step_narrow
            kept_whole += step_whole
        else:
            end = len(text)
        lines.append(text[:end])
        line_cut = True
        return False

    def pieces() -> Iterator[bytes]:
        if rest is not None:
            yield rest
        while (data := next_chunk()) is not None:
            yield data

    carry = b""
    # Where reading stopped, and where the unread tail starts: "count", "cut"
    # (a whole line cut) and "refused" (a line longer than the carry, left out
    # whole) at a line start, "budget" after the line that didn't fit,
    # "cut_mid" inside the cut line.
    stop: str | None = None
    tail = b""
    source = pieces()
    for data in source:
        if not data:
            continue
        nonempty = True
        ended_newline = data.endswith(b"\n")
        start = 0
        while stop is None:
            if len(lines) >= count:
                stop, tail = "count", carry + data[start:]
                break
            index = data.find(b"\n", start)
            if index == -1:
                carry += data[start:]
                if len(carry) > byte_cap:
                    head = codecs.getincrementaldecoder("utf-8")("strict").decode(
                        carry[:byte_cap], final=False
                    )
                    take(head)
                    if line_cut:
                        stop, tail = "cut_mid", carry[byte_cap:]
                    else:
                        stop, tail = "refused", carry
                break
            raw = carry + data[start:index]
            carry = b""
            start = index + 1
            if raw.endswith(b"\r"):
                raw = raw[:-1]
            if not take(raw.decode("utf-8")):
                stop = "cut" if line_cut else "budget"
                tail = data[start:]
                break
        if stop is not None:
            break
    if stop is None:
        if carry and len(lines) < count:
            if not take(carry.decode("utf-8")):
                stop = "cut" if line_cut else "budget"
        elif carry:
            stop, tail = "count", carry
    if stop is None:
        return LineWindow(tuple(lines), first, True, False, False, first + len(lines) - 1, scanned)

    # What follows the window: whether anything does, and how many lines.
    newlines = tail.count(b"\n")
    more = bool(tail)
    tail_ends = tail.endswith(b"\n") if tail else True
    counted = len(tail)
    total_known = counted <= LINE_COUNT_TAIL_BYTES
    try:
        for data in source if total_known else ():
            if not data:
                continue
            more = True
            newlines += data.count(b"\n")
            tail_ends = data.endswith(b"\n")
            counted += len(data)
            if counted > LINE_COUNT_TAIL_BYTES:
                total_known = False
                break
    except ReadStopped as exc:
        if exc.reason != "deadline":
            raise
        total_known = False
    if not total_known:
        more = True
    last = first + len(lines) - 1
    after = _line_count(newlines, tail_ends, more)
    if stop == "budget":
        after += 1
        more = True
    elif stop == "cut_mid" and more and total_known:
        # The tail's first "line" is the rest of the cut one.
        after -= 1
        more = after > 0
    total = last + after if total_known else None
    return LineWindow(
        tuple(lines),
        first,
        not more,
        line_cut,
        budget_cut or (stop == "budget"),
        total,
        scanned,
    )


@dataclass(frozen=True)
class SearchSource:
    path: str
    blob: Path
    encoding: str
    project_id: str | None = None


@dataclass(frozen=True)
class SearchMatch:
    path: str
    line: int
    snippet: str


@dataclass(frozen=True)
class SearchResult:
    """``search_text``'s answer: the matches in source order, how many
    sources were searched to their end (or to the per-file cap), how many
    couldn't be read (gone or damaged), how many had a match, and which
    budget stopped it (``bytes``, ``deadline``, ``matches``) or None."""

    matches: tuple[SearchMatch, ...]
    searched: int
    unreadable: int
    files_with_matches: int
    stopped: str | None


class _SearchStop(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _snippet(line: str, at: int, length: int, context: int) -> str:
    start = max(0, at - context)
    end = min(len(line), at + length + context)
    return ("…" if start > 0 else "") + line[start:end] + ("…" if end < len(line) else "")


def search_text(
    sources: Sequence[SearchSource],
    needle: str,
    *,
    max_bytes: int,
    deadline: float,
    max_matches: int,
    per_file: int,
    cancel: threading.Event,
    context: int = 100,
) -> SearchResult:
    """Lines of ``sources`` containing ``needle``, literally and ignoring
    case: an ASCII phrase is found in the raw UTF-8 chunks lowered (ASCII
    bytes never occur inside a multibyte sequence), any other is compared
    NFC-normalised (``normal``) and casefolded. One match per line, each a
    ``context``-character snippet either side with ``…`` where cut; at most
    ``per_file`` per source and ``max_matches`` in all, over at most
    ``max_bytes`` read before ``deadline`` (``time.monotonic``). ``cancel``
    is checked per chunk and per hit: ``ReadStopped``. Synchronous, for the
    tool pool."""
    ascii_needle = needle.isascii()
    lowered = needle.lower().encode() if ascii_needle else b""
    folded = normal(needle).casefold()
    overlap = len(lowered) if ascii_needle else 4 * len(folded)
    matches: list[SearchMatch] = []
    scanned = searched = unreadable = with_matches = 0
    stopped: str | None = None

    def decode_line(raw: bytes) -> str:
        text = raw.decode("utf-8")
        return text.removesuffix("\r")

    def interrupted() -> None:
        _check_stop(cancel, math.inf)
        if time.monotonic() > deadline:
            raise _SearchStop("deadline")

    def find(block: bytes, first_line: int, skip_line: int) -> Iterator[tuple[int, str, int]]:
        """``(line number, line, character offset)`` of each line in the
        block with a hit, skipping ``skip_line`` (already matched). Lazy, so
        the caps end the work, with the cancel flag and the deadline checked
        between hits: a block is up to ``SEARCH_LINE_BYTES`` plus a chunk."""
        if ascii_needle:
            low = block.lower()
            position = low.find(lowered)
            line_no, counted_to = first_line, 0
            while position != -1:
                interrupted()
                start = block.rfind(b"\n", 0, position) + 1
                end = block.find(b"\n", position)
                end = len(block) if end == -1 else end
                line_no += block.count(b"\n", counted_to, start)
                counted_to = start
                if line_no != skip_line:
                    line = decode_line(block[start:end])
                    at = len(block[start:position].decode("utf-8", "replace"))
                    yield line_no, line, at
                position = low.find(lowered, end + 1) if end < len(block) else -1
            return
        text = block.decode("utf-8")
        transformed = normal(text).casefold()
        position = transformed.find(folded)
        if position == -1:
            return
        originals = text.split("\n")
        index = counted_to = 0
        while position != -1:
            interrupted()
            index += transformed.count("\n", counted_to, position)
            counted_to = position
            if first_line + index != skip_line:
                line = normal(originals[index])
                line = line.removesuffix("\r")
                at = max(0, line.casefold().find(folded))
                yield first_line + index, line, at
            end = transformed.find("\n", position)
            position = transformed.find(folded, end + 1) if end != -1 else -1

    def boundary(data: bytes, cut: int) -> int:
        while 0 < cut < len(data) and data[cut] & 0xC0 == 0x80:
            cut -= 1
        return cut

    def full() -> bool:
        return len(matches) >= max_matches

    try:
        for source in sources:
            if full():
                stopped = "matches"
                break
            if scanned >= max_bytes:
                raise _SearchStop("bytes")
            found = 0
            line_no = 1
            matched = 0
            carry = b""

            def record(hits: Iterable[tuple[int, str, int]], path: str = source.path) -> None:
                nonlocal found, matched
                for hit_line, line, at in hits:
                    if found >= per_file or full():
                        return
                    found += 1
                    matched = hit_line
                    snippet = _snippet(line, at, len(needle), context)
                    matches.append(SearchMatch(path, hit_line, snippet))

            try:
                for chunk in iter_utf8(source.blob, source.encoding, source.project_id):
                    _check_stop(cancel, math.inf)
                    if time.monotonic() > deadline:
                        raise _SearchStop("deadline")
                    if scanned >= max_bytes:
                        raise _SearchStop("bytes")
                    scanned += len(chunk)
                    data = carry + chunk
                    cut = data.rfind(b"\n")
                    if cut != -1:
                        block, carry = data[:cut], data[cut + 1 :]
                        record(find(block, line_no, matched))
                        line_no += block.count(b"\n") + 1
                    elif len(data) > SEARCH_LINE_BYTES:
                        # One long line: searched in windows, the overlap carried.
                        window = boundary(data, len(data) - overlap)
                        record(itertools.islice(find(data[:window], line_no, matched), 1))
                        carry = data[window:]
                    else:
                        carry = data
                    if found >= per_file or full():
                        break
                else:
                    if carry:
                        record(itertools.islice(find(carry, line_no, matched), 1))
            except (OSError, KeyError, UnicodeDecodeError, blobcrypt.DamagedFile):
                unreadable += 1
                continue
            searched += 1
            with_matches += 1 if found else 0
    except _SearchStop as exc:
        stopped = exc.reason
        with_matches = len({match.path for match in matches})
    if stopped is None and full() and searched < len(sources):
        stopped = "matches"
    return SearchResult(tuple(matches), searched, unreadable, with_matches, stopped)


def _touch(path: Path) -> None:
    """Mark a rendition used for the idle eviction, at most once per
    ``CACHE_TOUCH_S``."""
    with contextlib.suppress(OSError):
        if time.time() - path.stat().st_mtime > CACHE_TOUCH_S:
            os.utime(path)


def _write_new(path: Path, data: bytes, project_id: str | None = None) -> None:
    if sealing(project_id):
        blobcrypt.write_bytes(path, project_id, data)
        return
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC, FILE_MODE)
    try:
        os.fchmod(fd, FILE_MODE)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
    finally:
        os.close(fd)


def _scratch(data_dir: Path, blob_id: str) -> Path:
    directory = preview_dir(data_dir, blob_id)
    make_dirs(directory)
    return directory / f".tmp-{new_id()}"


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


def image_rendition(data_dir: Path, blob_id: str, max_dim: int) -> Path | None:
    """The blob's downscaled copy at ``max_dim``, touched, or None."""
    directory = preview_dir(data_dir, blob_id)
    for extension in ("png", "jpg"):
        path = directory / f"image-{max_dim}.{extension}"
        if path.is_file():
            _touch(path)
            return path
    return None


def write_image_rendition(
    data_dir: Path, blob_id: str, max_dim: int, project_id: str | None = None
) -> Path:
    """Decode the blob (a reader-``image`` version: at most
    ``IMAGE_READER_MAX_BYTES``) into its downscaled copy — the attachment
    upload's processing — and drop its copies at other sizes. Raises
    ``attachments.UnsupportedType`` / ``ImageTooLarge`` / ``OSError``; for
    the transcode pool."""
    with (
        open_blob(blob_path(data_dir, blob_id), project_id) as handle,
        Image.open(handle, formats=attachments.IMAGE_FORMATS) as image,
    ):
        processed = attachments.decode_image(image, max_dim=max_dim)
    scratch = _scratch(data_dir, blob_id)
    target = scratch.parent / f"image-{max_dim}.{processed.extension}"
    try:
        _write_new(scratch, processed.data, project_id)
        os.replace(scratch, target)
    except BaseException:
        _remove(scratch)
        raise
    for other in scratch.parent.glob("image-*"):
        if other != target:
            _remove(other)
    return target


def pdf_set_dir(data_dir: Path, blob_id: str, max_dim: int, cap: int) -> Path:
    return preview_dir(data_dir, blob_id) / f"pdf-{max_dim}-{cap}"


def pdf_rendition(data_dir: Path, blob_id: str, max_dim: int, cap: int) -> dict[str, int] | None:
    """The rendered set's ``{pages, total}`` (its ``meta.json``, touched),
    or None when there is none (or a broken one)."""
    meta_path = pdf_set_dir(data_dir, blob_id, max_dim, cap) / "meta.json"
    try:
        meta = json.loads(meta_path.read_text())
        pages, total = int(meta["pages"]), int(meta["total"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if pages < 1 or total < pages:
        return None
    _touch(meta_path)
    return {"pages": pages, "total": total}


def new_pdf_scratch(data_dir: Path, blob_id: str) -> Path:
    scratch = _scratch(data_dir, blob_id)
    os.mkdir(scratch, DIR_MODE)
    return scratch


def install_pdf_set(
    data_dir: Path, blob_id: str, max_dim: int, cap: int, scratch: Path, pages: int, total: int
) -> int:
    """Finish a render: ``meta.json`` into the scratch set, the set renamed
    into place, and the blob's sets at other sizes or caps removed. Returns
    the set's bytes."""
    _write_new(scratch / "meta.json", json.dumps({"pages": pages, "total": total}).encode())
    target = pdf_set_dir(data_dir, blob_id, max_dim, cap)
    _remove(target)
    os.replace(scratch, target)
    for other in target.parent.glob("pdf-*"):
        if other != target:
            _remove(other)
    return _tree_bytes(target)


def pdf_page(data_dir: Path, blob_id: str, max_dim: int, cap: int, number: int) -> Path | None:
    """Page ``number`` (1-based) of the rendered set, or None."""
    meta = pdf_rendition(data_dir, blob_id, max_dim, cap)
    if meta is None or not 1 <= number <= meta["pages"]:
        return None
    directory = pdf_set_dir(data_dir, blob_id, max_dim, cap)
    for extension in ("png", "jpg"):
        path = directory / f"page-{number:04d}.{extension}"
        if path.is_file():
            return path
    return None


# --- the janitor -------------------------------------------------------------
# Called from attachments.run_janitor's hourly sweep and from the admin's
# disk page (routes.admin_disk). Filesystem walks and unlinks run in
# threads; the database is only ever read here (a test pins it with a
# SQLite authorizer).


def _listing(directory: Path) -> list[Path]:
    try:
        return list(directory.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []


def _sweep_parts(data_dir: Path, live: frozenset[str], now: float) -> dict[str, int]:
    count = size = 0
    for path in _listing(data_dir / STORE_DIR / "incoming"):
        upload_id = path.name.removesuffix(".part")
        if upload_id == path.name or not _ID.fullmatch(upload_id) or upload_id in live:
            continue
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and now - info.st_mtime > PART_TTL_S:
                path.unlink()
                count += 1
                size += info.st_size
        except FileNotFoundError:
            continue
        except OSError:
            logger.warning("project store janitor: a stale upload could not be removed")
    return attachments.removed(count, size)


def _blob_files(data_dir: Path) -> tuple[list[tuple[str, float, int]], int]:
    """Every blob file as ``(id, mtime, size)``, and how many names under
    ``blobs/`` aren't blob files (skipped)."""
    files: list[tuple[str, float, int]] = []
    skipped = 0
    for fan in _listing(data_dir / STORE_DIR / "blobs"):
        if fan.is_symlink() or not fan.is_dir():
            skipped += 1
            continue
        for path in _listing(fan):
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            blob_file = _ID.fullmatch(path.name) and path.name[:2] == fan.name
            if blob_file and stat.S_ISREG(info.st_mode):
                files.append((path.name, info.st_mtime, info.st_size))
            else:
                skipped += 1
    return files, skipped


async def _known_blobs(conn: aiosqlite.Connection, ids: Sequence[str]) -> set[str]:
    known: set[str] = set()
    for start in range(0, len(ids), _ID_BATCH):
        batch = ids[start : start + _ID_BATCH]
        async with conn.execute(
            f"SELECT id FROM file_blobs WHERE id IN ({','.join('?' * len(batch))})", batch
        ) as cursor:
            known.update(row[0] for row in await cursor.fetchall())
    return known


async def rowless_blobs(
    conn: aiosqlite.Connection, data_dir: Path, live: frozenset[str], now: float
) -> tuple[list[tuple[str, int]], int, int]:
    """Blob files older than ``BLOB_GRACE_S``, not live, that no
    ``file_blobs`` row names, as ``(id, size)``; plus the count of all blob
    files and of the names skipped."""
    files, skipped = await asyncio.to_thread(_blob_files, data_dir)
    candidates = {
        blob_id: size
        for blob_id, mtime, size in files
        if now - mtime > BLOB_GRACE_S and blob_id not in live
    }
    known = await _known_blobs(conn, list(candidates))
    rowless = [(blob_id, size) for blob_id, size in candidates.items() if blob_id not in known]
    return rowless, len(files), skipped


def unlink_blobs_sized(data_dir: Path, blobs: Sequence[tuple[str, int]]) -> dict[str, int]:
    """``unlink_blobs``, reported as ``removed(files, bytes)`` over the
    files actually gone. Synchronous, for a thread."""
    unlink_blobs(data_dir, [blob_id for blob_id, _ in blobs])
    gone = [size for blob_id, size in blobs if not os.path.lexists(blob_path(data_dir, blob_id))]
    return attachments.removed(len(gone), sum(gone))


async def sweep_store(
    conn: aiosqlite.Connection, data_dir: Path, live: Iterable[str], state: dict[str, Any]
) -> dict[str, dict[str, int]]:
    """Stale ``.part`` uploads (older than ``PART_TTL_S``, not live), then
    blob files no row names (older than ``BLOB_GRACE_S``, not live) — unless
    the brake holds: ``file_blobs`` is empty, or more than
    ``ORPHAN_BRAKE_MIN`` row-less files are over ``ORPHAN_BRAKE_FRACTION``
    of them all. Then nothing is deleted, ``state["brake"]`` is set,
    ``state["strays"]`` holds ``{files, bytes, all_files}`` (None otherwise)
    and a WARNING says so every sweep, until the admin's stray review or the
    operator's ``orphans --delete`` removes them (or the rows come back).
    Returns ``{abandoned_uploads, strays_removed, strays_held}``, each
    ``attachments.removed(count, bytes)``."""
    kept = frozenset(live)
    now = time.time()
    parts = await asyncio.to_thread(_sweep_parts, data_dir, kept, now)
    rowless, total, skipped = await rowless_blobs(conn, data_dir, kept, now)
    brake = False
    if rowless:
        async with conn.execute("SELECT EXISTS (SELECT 1 FROM file_blobs)") as cursor:
            empty = not (await cursor.fetchone())[0]
        brake = empty or (
            len(rowless) > ORPHAN_BRAKE_MIN and len(rowless) > ORPHAN_BRAKE_FRACTION * total
        )
    stray_bytes = sum(size for _, size in rowless)
    state["brake"] = brake
    state["strays"] = (
        {"files": len(rowless), "bytes": stray_bytes, "all_files": total} if brake else None
    )
    removed = held = attachments.removed()
    if brake:
        held = attachments.removed(len(rowless), stray_bytes)
        logger.warning(
            "project store janitor paused: %d of %d blob files have no database row;"
            " review them on the admin's Disk page, or check, then run"
            " `python -m bungalow.filestore orphans --delete`",
            len(rowless),
            total,
        )
    elif rowless:
        removed = await asyncio.to_thread(unlink_blobs_sized, data_dir, rowless)
    if parts["count"] or removed["count"] or skipped:
        logger.info(
            "project store janitor: %d stale upload(s) and %d row-less blob(s) removed,"
            " %d unknown name(s) skipped",
            parts["count"],
            removed["count"],
            skipped,
        )
    return {"abandoned_uploads": parts, "strays_removed": removed, "strays_held": held}


def _previews_root(data_dir: Path) -> Path:
    return data_dir / CACHE_DIR / PREVIEWS_DIR


def _preview_names(data_dir: Path) -> list[str]:
    root = _previews_root(data_dir)
    return [path.name for path in _listing(root) if _ID.fullmatch(path.name)]


def _mtime(path: Path, default: float) -> float:
    try:
        return path.lstat().st_mtime
    except OSError:
        return default


def _tree_bytes(root: Path) -> int:
    total = 0
    for directory, _, names in os.walk(root):
        for name in names:
            with contextlib.suppress(OSError):
                info = os.lstat(os.path.join(directory, name))
                if stat.S_ISREG(info.st_mode):
                    total += info.st_size
    return total


def _last_used(item: Path, now: float) -> float:
    """A rendition's touched mtime: an image copy's own, a PDF set's
    ``meta.json``'s (the directory's when it has none)."""
    if item.name.startswith("pdf-"):
        meta = item / "meta.json"
        return _mtime(meta if meta.exists() else item, now)
    return _mtime(item, now)


def _renditions(data_dir: Path, now: float) -> list[tuple[float, int, Path]]:
    """Every rendition, image copies and PDF sets alike, as ``(last used,
    bytes, path)``."""
    found: list[tuple[float, int, Path]] = []
    for directory in _listing(_previews_root(data_dir)):
        if directory.is_symlink() or not directory.is_dir():
            continue
        for item in _listing(directory):
            if item.name.startswith("pdf-"):
                found.append((_last_used(item, now), _tree_bytes(item), item))
            elif item.name.startswith("image-"):
                with contextlib.suppress(OSError):
                    found.append((_last_used(item, now), item.lstat().st_size, item))
    return found


def _evict_lru(data_dir: Path, total: int, now: float) -> tuple[dict[str, int], int]:
    """The least recently used renditions removed until the cache is under
    ``CACHE_EVICT_TO`` of its budget: ``(removed(evicted, bytes), bytes
    left)``. One used within ``CACHE_TOUCH_S`` may be on screen (its mtime
    is only that fine), so those go only while the cache is over the budget
    itself."""
    evicted = freed = 0
    for used, size, item in sorted(_renditions(data_dir, now), key=lambda found: found[0]):
        target = CACHE_EVICT_TO if now - used > CACHE_TOUCH_S else 1.0
        if total <= target * CACHE_BUDGET_BYTES:
            break
        _remove(item)
        total -= size
        evicted += 1
        freed += size
    return attachments.removed(evicted, freed), total


# The janitor's sweep and a preview route's eviction each measure the cache
# and remove from it; one at a time, so neither counts what the other took.
_CACHE_LOCK = threading.Lock()


def evict_cache(data_dir: Path) -> int:
    """The budget pass alone, for a preview about to render while its
    running figure says the cache is over ``CACHE_BUDGET_BYTES``: the
    cache measured, the least recently used renditions evicted when it is
    over, and its size afterwards. Synchronous, for a thread."""
    with _CACHE_LOCK:
        total = _tree_bytes(_previews_root(data_dir))
        if total > CACHE_BUDGET_BYTES:
            evicted, total = _evict_lru(data_dir, total, time.time())
            logger.info(
                "preview cache over its budget: %d rendition(s) evicted", evicted["count"]
            )
        return total


def _item_bytes(item: Path) -> int:
    if item.is_dir() and not item.is_symlink():
        return _tree_bytes(item)
    try:
        info = item.lstat()
    except OSError:
        return 0
    return info.st_size if stat.S_ISREG(info.st_mode) else 0


def _prune_cache(
    data_dir: Path, orphans: set[str], now: float
) -> tuple[dict[str, int], dict[str, int], int]:
    with _CACHE_LOCK:
        count = size = 0
        for directory in _listing(_previews_root(data_dir)):
            if directory.name in orphans:
                size += _item_bytes(directory)
                _remove(directory)
                count += 1
                continue
            if directory.is_symlink() or not directory.is_dir():
                continue
            for item in _listing(directory):
                if item.name.startswith(".tmp-"):
                    stale = now - _mtime(item, now) > PART_TTL_S
                elif item.name.startswith(("image-", "pdf-")):
                    stale = now - _last_used(item, now) > CACHE_IDLE_S
                else:
                    continue
                if stale:
                    size += _item_bytes(item)
                    _remove(item)
                    count += 1
        total = _tree_bytes(_previews_root(data_dir))
        evicted = attachments.removed()
        if total > CACHE_BUDGET_BYTES:
            evicted, total = _evict_lru(data_dir, total, now)
        return attachments.removed(count, size), evicted, total


def _measured(state: dict[str, Any], cache_bytes: int) -> None:
    """A fresh measurement of the cache: the admin page's figure, and the
    preview routes' running one restarted from it."""
    state["cache_bytes"] = state["cache_reckoned"] = cache_bytes
    state["cache_measured_at"] = attachments.now_iso()


async def sweep_cache(
    conn: aiosqlite.Connection, data_dir: Path, state: dict[str, Any]
) -> dict[str, dict[str, int]]:
    """The preview cache: a blob's directory once its row is gone, render
    scratch older than ``PART_TTL_S``, renditions idle longer than
    ``CACHE_IDLE_S`` (an image copy by its mtime, a PDF set by its
    ``meta.json``'s), then — still over ``CACHE_BUDGET_BYTES`` — the least
    recently used renditions until under ``CACHE_EVICT_TO`` of it. Records
    ``state["cache_bytes"]`` and ``state["cache_measured_at"]`` for the
    admin page, and restarts the preview routes' running figure
    (``state["cache_reckoned"]``) from it. Returns ``{previews_removed,
    previews_evicted}``, each ``attachments.removed(count, bytes)``."""
    names = await asyncio.to_thread(_preview_names, data_dir)
    known = await _known_blobs(conn, names)
    removed, evicted, cache_bytes = await asyncio.to_thread(
        _prune_cache, data_dir, set(names) - known, time.time()
    )
    _measured(state, cache_bytes)
    if removed["count"] or evicted["count"]:
        logger.info(
            "preview cache janitor: %d item(s) removed, %d evicted over the budget",
            removed["count"],
            evicted["count"],
        )
    return {"previews_removed": removed, "previews_evicted": evicted}


def _clear_cache(data_dir: Path, rendering: Callable[[], frozenset[str]]) -> tuple[int, int]:
    with _CACHE_LOCK:
        removed = 0
        now = time.time()
        for directory in _listing(_previews_root(data_dir)):
            if directory.is_symlink() or not directory.is_dir():
                removed += _item_bytes(directory)
                _remove(directory)
                continue
            if directory.name in rendering():
                continue
            for item in _listing(directory):
                if item.name.startswith(("image-", "pdf-")) or (
                    item.name.startswith(".tmp-") and now - _mtime(item, now) > PART_TTL_S
                ):
                    removed += _item_bytes(item)
                    _remove(item)
        return removed, _tree_bytes(_previews_root(data_dir))


async def clear_cache(
    data_dir: Path, rendering: Callable[[], frozenset[str]], state: dict[str, Any]
) -> dict[str, int]:
    """The admin's Clear preview cache: every rendition and stale scratch
    under ``cache/previews/`` removed, but none in the directories of the
    blobs ``rendering()`` names (renders in flight, asked again for each
    directory), then the cache measured afresh. ``{removed_bytes,
    cache_bytes}``. Blob directories and young scratch stay, for a render
    that registers mid-clear. An open viewer asks for its renditions again."""
    removed, cache_bytes = await asyncio.to_thread(_clear_cache, data_dir, rendering)
    _measured(state, cache_bytes)
    return {"removed_bytes": removed, "cache_bytes": cache_bytes}


# --- the operator command ----------------------------------------------------


async def _orphans(data_dir: Path, *, delete: bool) -> int:
    conn = await connect(db_path(data_dir))
    try:
        rowless, _, _ = await rowless_blobs(conn, data_dir, frozenset(), time.time())
    finally:
        await conn.close()
    total = sum(size for _, size in rowless)
    print(
        f"{len(rowless)} blob file(s) with no database row, older than"
        f" {BLOB_GRACE_S // 60} minutes: {total} bytes"
    )
    if delete and rowless:
        removed = unlink_blobs(data_dir, [blob_id for blob_id, _ in rowless])
        print(f"deleted {removed}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m bungalow.filestore orphans [--delete]`` — inside the
    container, against ``BUNGALOW_DATA_DIR``. Counts the blob files no
    database row names (past the grace period); ``--delete`` deletes them,
    ignoring the janitor's brake. For after a crash mid-delete or a
    deliberate restore, once the operator has checked."""
    parser = argparse.ArgumentParser(prog="python -m bungalow.filestore")
    commands = parser.add_subparsers(dest="command", required=True)
    orphans = commands.add_parser(
        "orphans", help="count the blob files no database row names"
    )
    orphans.add_argument(
        "--delete", action="store_true", help="delete them, even while the janitor is paused"
    )
    args = parser.parse_args(argv)
    return asyncio.run(_orphans(load_settings().data_dir, delete=args.delete))


if __name__ == "__main__":
    sys.exit(main())
