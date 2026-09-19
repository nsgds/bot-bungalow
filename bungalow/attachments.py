"""Attachment storage: byte sniffing, image transcoding, text inlining,
the uid-scoped on-disk layout, and the orphan janitor.

Shared by the upload/serve routes and the send path (history assembly).
Classification is two synchronous phases — ``sniff`` (a header parse or a
UTF-8 check: cheap) and ``decode_image`` (the Pillow decode: hundreds of MB
at the pixel cap) — so ``routes.attachments`` can run them on different
thread pools; ``sniff_and_process`` is both in one call. Nothing here logs a
filename or file content: logs carry ids, kinds, sizes and counts.
"""

import asyncio
import base64
import contextlib
import io
import math
import os
import re
import unicodedata
import urllib.parse
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import aiosqlite
from PIL import Image, ImageOps

from bungalow.db import connect, db_path
from bungalow.log import logger

ATTACHMENTS_DIR = "attachments"
# Uploads never linked to a sent message within this window are deleted.
ORPHAN_TTL_S = 24 * 3600
JANITOR_INTERVAL_S = 3600

# Pixel budget for decoding ONE upload, enforced by ``sniff`` on the
# header-declared size — after ``Image.open`` (which parses headers only) and
# before anything decodes, the same point Pillow's own check runs at. The
# envelope is MEASURED, not reasoned: a near-cap WebP peaks at ~3.9x its raw
# RGBA buffer (Pillow decodes it through WebPAnimDecoder, which holds two
# full canvases on top of its own; PNG and JPEG peak lower — resample
# intermediates, an in-place EXIF transpose), and ``DECODE_PEAK_MULTIPLIER``
# rounds that up. At 25 MP the raw buffer is 100 MB and one decode ~400 MB;
# ``routes.attachments`` runs at most two at once, and compose.yml's memory
# limit is derived from exactly these numbers — change one, re-derive the
# other. 25 MP still admits a 24 MP phone photo; larger camera originals get
# a 413 naming the limit (the stored result is at most ``max_dim`` square
# anyway, and JPEGs decode reduced via ``draft``). Pillow's tiering (warn
# past N, error past 2N) cannot express one threshold without a warning
# band, so its check is switched off explicitly rather than duplicated: a
# bomb-sized header is a 413, not a log line plus a 413.
MAX_IMAGE_PIXELS = 25_000_000
DECODE_PEAK_MULTIPLIER = 4
Image.MAX_IMAGE_PIXELS = None

# Rough by design: ~4 characters per token for English prose; code and
# non-Latin scripts run denser. Used for the upload-time budget check and the
# on-upload estimate shown to the user, never as ground truth.
CHARS_PER_TOKEN = 4
# Fixed per-image prompt cost: stored as an image's ``token_estimate`` at
# upload and charged per ``image_url`` part by ``upstream.est_prompt_tokens``
# (the output-cap clamp and the send-time fit check). Real costs vary by
# engine and resolution, and downscaling makes them roughly constant — this
# only keeps an image from counting as free.
IMAGE_TOKEN_ESTIMATE = 1024

FILENAME_MAX_CHARS = 255

_SAFE_UID = re.compile(r"[A-Za-z0-9._-]+")
_BACKTICK_RUN = re.compile(r"`+")
# The only Pillow plugins consulted (binary raster formats). Without an
# allowlist ``Image.open`` tries every registered plugin: EPS shells out to
# Ghostscript with no timeout when ``gs`` is on PATH (a ``{ } loop`` body
# parks the worker thread for good), and the text-encoded formats (XPM, XBM,
# ASCII PBM/PGM/PPM) would turn a source file into pixels. Anything not
# listed falls through to the text / 415 path; extend the tuple rather than
# dropping the allowlist. AVIF rides on the libavif the Pillow wheel bundles
# (``PIL.features.check("avif")``); a build without it just falls through.
IMAGE_FORMATS: tuple[str, ...] = ("PNG", "JPEG", "GIF", "WEBP", "BMP", "TIFF", "AVIF")
# Modes PNG can hold; anything else is converted before encoding.
_PNG_MODES = frozenset({"1", "L", "LA", "P", "RGB", "RGBA", "I", "I;16"})
# ISO-BMFF brands Pillow cannot decode without pillow-heif (not shipped).
_HEIF_BRANDS = frozenset(
    {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1"}
)
# Bidi controls are category Cf, so the Cc filter misses them: the
# embedding/override/isolate controls AND the implicit marks (LRM, RLM, ALM)
# all reorder the displayed extension ("gpj.exe" renders as "exe.jpg").
_BIDI_CONTROLS = frozenset(
    "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f\u061c"
)
_DROP_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})
# UTF-16 recognition for the typed 415: a BOM, or — Latin text saved
# without one — NUL in every second byte of the head with printable bytes
# between them (either byte order). "Printable" is ASCII and Latin-1 minus
# the C0/C1 controls and DEL, plus tab, LF and CR.
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")
UTF16_PROBE_BYTES = 64
_UTF16_TEXT_BYTES = (
    frozenset(b"\t\n\r") | frozenset(range(0x20, 0x7F)) | frozenset(range(0xA0, 0x100))
)


class UnsupportedType(Exception):
    """Bytes are neither a decodable image nor UTF-8 text (→ 415). The
    message is user-facing: it names what the bytes were recognised as
    (HEIC/HEIF, PDF, an Office package, a ZIP, UTF-16) and the way out."""


class ImageTooLarge(Exception):
    """Declared pixel count over ``MAX_IMAGE_PIXELS`` — a decompression bomb (→ 413)."""


@dataclass(frozen=True, slots=True)
class Processed:
    """Result of ``sniff_and_process``: what to store and how to describe it."""

    kind: Literal["image", "text", "document"]
    mime: str
    data: bytes
    extension: str
    token_estimate: int  # text: ceil(chars / 4); image: IMAGE_TOKEN_ESTIMATE


@dataclass(frozen=True)
class PendingPdf:
    """``sniff``'s answer for a PDF: nothing decoded — the route renders it
    through ``bungalow.pdf`` (a child process) into page images."""

    data: bytes


def now_iso() -> str:
    """created_at for attachment rows. Fixed microsecond width so the
    janitor's string comparison against a cutoff in the same format is exact."""
    return datetime.now(UTC).isoformat(timespec="microseconds")


def uid_segment(uid: str) -> str:
    """Filesystem-safe directory name for a uid: the uid itself when it is
    ``[A-Za-z0-9._-]+`` (and not a dot-only name), else urlsafe base64 without
    padding."""
    if _SAFE_UID.fullmatch(uid) and uid.strip("."):
        return uid
    return base64.urlsafe_b64encode(uid.encode("utf-8")).decode("ascii").rstrip("=")


def sanitize_filename(name: str | None) -> str:
    """Display-only client filename: control characters (CR/LF/TAB, DEL, C1),
    line/paragraph separators and bidi controls removed, trimmed, capped at
    ``FILENAME_MAX_CHARS``; ``"file"`` when nothing is left. Path separators
    stay — the name is never used to locate anything."""
    if not name:
        return "file"
    cleaned = "".join(
        ch
        for ch in name
        if unicodedata.category(ch) not in _DROP_CATEGORIES and ch not in _BIDI_CONTROLS
    ).strip()
    return cleaned[:FILENAME_MAX_CHARS] or "file"


def estimate_tokens(text: str) -> int:
    """``ceil(chars / CHARS_PER_TOKEN)`` — rough, see the constant."""
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def inline_text_block(filename: str, text: str, *, preceding: str = "") -> str:
    """The upstream representation of a text attachment, appended after the
    user's content: a fenced block whose info string names the file
    (``text name="…"``) and whose backtick run is one longer than the longest
    run in ``text`` AND in ``preceding`` — the message text it is appended
    to — with a minimum of 3. The file cannot close its own fence, and a
    fence the user left open in ``preceding`` cannot swallow the block: an
    opener carrying an info string is never a closer (CommonMark), and this
    block's closer is long enough to close the user's, so the file text ends
    inside a fence the model sees closed. The name rides in the info string
    — no bracket label a ``]`` in the filename could truncate — with quotes
    and backticks removed (a backtick fence's info string may hold neither)."""
    runs = (len(m.group()) for m in _BACKTICK_RUN.finditer(preceding + "\n" + text))
    fence = "`" * max(3, max(runs, default=0) + 1)
    name = sanitize_filename(filename).replace('"', "").replace("`", "").strip() or "file"
    return f'\n\n{fence}text name="{name}"\n{text}\n{fence}'



def rows_out(rows: Iterable[Mapping[str, Any] | aiosqlite.Row]) -> list[dict[str, Any]]:
    """The ``attachments`` array carried by every message object. A page of a
    PDF carries ``source_id`` (its document row) and ``page`` (1-based);
    everything else has both null."""
    return [
        {
            "id": row["id"],
            "kind": row["kind"],
            "filename": row["filename"],
            "mime": row["mime"],
            "size": row["size"],
            "source_id": _row_get(row, "source_id"),
            "page": _row_get(row, "page"),
        }
        for row in rows
    ]


def _row_get(row: Mapping[str, Any] | aiosqlite.Row, key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def content_disposition(disposition: Literal["inline", "attachment"], filename: str) -> str:
    """RFC 6266 value: an ASCII ``filename=`` fallback (quotes, backslashes,
    CR/LF removed) plus the percent-encoded UTF-8 ``filename*``."""
    clean = "".join(ch for ch in filename if ch not in '\r\n"\\')
    ascii_name = clean.encode("ascii", "ignore").decode("ascii").strip() or "file"
    encoded = urllib.parse.quote(clean, safe="")
    return f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"


# --- sniffing & transcoding --------------------------------------------------


def _looks_heif(data: bytes) -> bool:
    return len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in _HEIF_BRANDS


def _looks_utf16(data: bytes) -> bool:
    """See ``_UTF16_BOMS``: a BOM, or the NUL-interleaved shape UTF-16 gives
    Latin text. Consulted for bytes the NUL / UTF-8 rules have refused, so
    a binary whose head happens to alternate NUL and text is named UTF-16."""
    if data.startswith(_UTF16_BOMS):
        return True
    head = data[:UTF16_PROBE_BYTES]
    if len(head) < 2:
        return False
    for text, nuls in ((head[0::2], head[1::2]), (head[1::2], head[0::2])):
        if not nuls.strip(b"\x00") and all(byte in _UTF16_TEXT_BYTES for byte in text):
            return True
    return False


def _unsupported_message(data: bytes) -> str:
    """The 415 detail for bytes that are neither an image nor UTF-8 text:
    names the type the head identifies (a ZIP local-file
    header, split into the Office packages by the entry paths a ZIP stores
    uncompressed; UTF-16) and what to attach instead. Prefix and substring
    checks over the bytes; no decoder or parser runs on them. "word/" is
    checked first: a Word package embedding a workbook holds both."""
    if data.startswith(b"PK\x03\x04"):
        if b"word/" in data:
            return "Word documents aren't supported — save as .txt or .md, or paste the text"
        if b"xl/" in data:
            return "Excel workbooks aren't supported — export a sheet as CSV"
        if b"ppt/" in data:
            return "PowerPoint files aren't supported — paste the text"
        return "ZIP archives aren't supported — attach the files inside"
    if _looks_utf16(data):
        return "this text file is UTF-16 — save it as UTF-8 and attach again"
    return "not an image or UTF-8 text file"


def _open_image(data: bytes) -> Image.Image | None:
    """Pillow's identification pass (headers only, nothing decoded) over
    ``IMAGE_FORMATS`` alone. None = not an image, whatever the plugin failure
    was."""
    try:
        return Image.open(io.BytesIO(data), formats=IMAGE_FORMATS)
    except Exception:  # noqa: BLE001 — any plugin failure means "not an image"
        return None


def _check_pixel_cap(image: Image.Image) -> None:
    width, height = image.size
    if width * height > MAX_IMAGE_PIXELS:
        raise ImageTooLarge(
            "image has too many pixels to decode safely"
            f" (the limit is {MAX_IMAGE_PIXELS // 1_000_000} megapixels)"
        )


def _process_image(image: Image.Image, max_dim: int) -> Processed:
    source_format = image.format
    _check_pixel_cap(image)  # ``sniff`` checked already; a direct caller gets the same bound
    try:
        # JPEG only (a no-op for the other formats): libjpeg decodes at 1/2,
        # 1/4 or 1/8 scale while staying at or above max_dim, so a 48 MP
        # photo never materializes at full size before the downscale below.
        image.draft(None, (max_dim, max_dim))
        image.load()
        # In place: the copy exif_transpose returns by default would double
        # the peak. A corrupt EXIF block must not reject an otherwise
        # decodable image: it stays unrotated instead.
        with contextlib.suppress(Exception):
            ImageOps.exif_transpose(image, in_place=True)
        if max(image.size) > max_dim:
            image.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        # Pillow reports a multi-frame JPEG (MPF APP2 segment — camera bursts,
        # stereo pairs) as MPO; load() decoded its first frame, and the file
        # is a JPEG to the user and to every viewer.
        if source_format in ("JPEG", "MPO"):
            if image.mode not in ("L", "RGB"):
                image = image.convert("RGB")  # CMYK JPEGs render wrong in some viewers
            mime, extension = "image/jpeg", "jpg"
            save_kwargs: dict[str, Any] = {"format": "JPEG", "quality": 90}
        else:
            if image.mode not in _PNG_MODES:
                has_alpha = "A" in image.mode or "transparency" in image.info
                image = image.convert("RGBA" if has_alpha else "RGB")
            mime, extension = "image/png", "png"
            save_kwargs = {"format": "PNG"}
        # Metadata dropped: EXIF (orientation is baked in now), ICC, XMP, text
        # chunks — Pillow re-emits some of these from ``info``. Palette
        # transparency stays: it is pixel data, not metadata.
        transparency = image.info.get("transparency")
        image.info = {} if transparency is None else {"transparency": transparency}
        out = io.BytesIO()
        image.save(out, **save_kwargs)
    except Exception as exc:  # truncated/corrupt data surfaces from any decoder
        raise UnsupportedType("image could not be decoded") from exc
    return Processed(
        kind="image",
        mime=mime,
        data=out.getvalue(),
        extension=extension,
        token_estimate=IMAGE_TOKEN_ESTIMATE,
    )


def sniff(data: bytes) -> Image.Image | Processed | PendingPdf:
    """Classification, phase one — cheap enough for the default thread pool:
    Pillow's header parse over ``IMAGE_FORMATS`` alone (nothing decoded), or
    the UTF-8 check. An image comes back as the open ``Image`` for
    ``decode_image``, after the pixel cap is applied — a bomb-sized header is
    refused before any decode is scheduled; text comes back finished. Raises
    ``ImageTooLarge`` (→ 413) and ``UnsupportedType`` (→ 415, with a message
    naming a recognised HEIC/HEIF, PDF, Office, ZIP or UTF-16 file and the way
    out — ``_unsupported_message``). The accepted set is unchanged by those
    messages, with one exception — a ``%PDF-`` header is refused even when the
    file is ASCII throughout: valid UTF-8 without a NUL is text whatever its
    first bytes say."""
    image = _open_image(data)
    if image is not None:
        try:
            _check_pixel_cap(image)
        except ImageTooLarge:
            image.close()
            raise
        return image
    if _looks_heif(data):
        raise UnsupportedType(
            "HEIC/HEIF images can't be decoded here — convert to JPEG or PNG first"
        )
    # A PDF header is unambiguous even when the whole file happens to be
    # ASCII (a hand-written minimal PDF) must never inline as text: it is
    # page-description code, not the document. M8.6: it renders instead.
    if data.startswith(b"%PDF-"):
        return PendingPdf(data)
    if b"\x00" in data:
        raise UnsupportedType(_unsupported_message(data))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise UnsupportedType(_unsupported_message(data)) from None
    return Processed(
        kind="text",
        mime="text/plain",
        data=data,
        extension="txt",
        token_estimate=estimate_tokens(text),
    )


def decode_image(image: Image.Image, *, max_dim: int) -> Processed:
    """Classification, phase two — the expensive half, for the bounded
    transcode pool: decode, transpose, downscale, re-encode (the rules under
    ``sniff_and_process``). Closes ``image``."""
    with image:
        return _process_image(image, max_dim)


def sniff_and_process(data: bytes, *, max_dim: int) -> Processed | PendingPdf:
    """Classify ``data`` by its bytes — never by extension or Content-Type —
    and produce what gets stored: ``sniff`` then, for an image,
    ``decode_image``, in one call.

    Image (Pillow opens it as one of ``IMAGE_FORMATS``): re-encoded with EXIF
    orientation applied, downscaled so ``max(w, h) <= max_dim``, metadata
    dropped; PNG stays PNG, JPEG (multi-frame MPO included) stays JPEG
    (quality 90), anything else becomes PNG; ``token_estimate`` is the fixed
    ``IMAGE_TOKEN_ESTIMATE``. Otherwise strict UTF-8 text (no NUL bytes —
    UTF-16 and most binaries decode 'validly' through NULs) is stored
    verbatim as text/plain with a character-count estimate. Raises
    ``ImageTooLarge`` for a bomb-sized header, ``UnsupportedType`` for
    everything else, its message naming a recognised HEIC/HEIF, PDF, Office,
    ZIP or UTF-16 file and what to attach instead.
    """
    sniffed = sniff(data)
    if isinstance(sniffed, Processed | PendingPdf):
        return sniffed
    return decode_image(sniffed, max_dim=max_dim)


# --- on-disk layout ----------------------------------------------------------


def attachments_root(data_dir: Path) -> Path:
    return data_dir / ATTACHMENTS_DIR


def new_stored_path(uid: str, attachment_id: str, extension: str) -> str:
    """Relative-to-data_dir path for a new file. Server-named: the client
    filename never reaches the filesystem."""
    return f"{ATTACHMENTS_DIR}/{uid_segment(uid)}/{attachment_id}.{extension}"


def stored_file(data_dir: Path, stored_path: str) -> Path:
    """Resolve a stored_path, refusing anything that lands outside
    ``data_dir/attachments`` (absolute paths, ``..`` segments, symlinks out)."""
    root = attachments_root(data_dir).resolve()
    candidate = (data_dir / stored_path).resolve()
    if candidate == root or not candidate.is_relative_to(root):
        raise ValueError("stored_path escapes the attachments root")
    return candidate


def write_file(data_dir: Path, stored_path: str, data: bytes) -> Path:
    """Durable write: temp file beside the target, fsync, atomic rename. The
    DB row is inserted only after this returns, so a row never points at a
    partial file. Synchronous — callers use ``asyncio.to_thread``."""
    target = stored_file(data_dir, stored_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.part")
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return target


async def read_data_url(path: Path, mime: str) -> str:
    """``data:<mime>;base64,…`` of the stored bytes — the image_url content
    part. Read and encoded off the event loop."""

    def _read() -> str:
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{encoded}"

    return await asyncio.to_thread(_read)


async def read_text(path: Path) -> str:
    """Stored text-attachment bytes as str (a leading BOM dropped), off-thread."""
    return await asyncio.to_thread(lambda: path.read_bytes().decode("utf-8-sig"))


def delete_files(data_dir: Path, stored_paths: Iterable[str]) -> int:
    """Best-effort unlink; returns how many were removed. Already-missing files
    are not failures. Logs counts only."""
    removed = failed = 0
    for stored_path in stored_paths:
        try:
            stored_file(data_dir, stored_path).unlink()
            removed += 1
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            failed += 1
    if failed:
        logger.warning("attachment file cleanup: %d removed, %d failed", removed, failed)
    return removed


# --- orphan janitor ----------------------------------------------------------


async def sweep_orphans(
    conn: aiosqlite.Connection, data_dir: Path, *, older_than_s: float = ORPHAN_TTL_S
) -> int:
    """Delete unlinked attachments (``message_id IS NULL``) created more than
    ``older_than_s`` ago — rows first, files after the commit — and return the
    count. Each DELETE re-checks the unlinked predicate: a send can link an
    upload between the SELECT and the DELETE, and a linked row's file must
    survive. A crash between commit and unlink leaves a row-less file, which
    nothing here reclaims (shell cleanup)."""
    cutoff = (datetime.now(UTC) - timedelta(seconds=older_than_s)).isoformat(
        timespec="microseconds"
    )
    cursor = await conn.execute(
        "SELECT id, stored_path FROM attachments WHERE message_id IS NULL AND created_at < ?",
        (cutoff,),
    )
    candidates = await cursor.fetchall()
    doomed: list[str] = []
    for row in candidates:
        cursor = await conn.execute(
            "DELETE FROM attachments WHERE id = ? AND message_id IS NULL", (row["id"],)
        )
        if cursor.rowcount == 1:
            doomed.append(row["stored_path"])
    await conn.commit()
    if doomed:
        await asyncio.to_thread(delete_files, data_dir, doomed)
        logger.info("attachment janitor removed %d orphan upload(s)", len(doomed))
    return len(doomed)


# Bound on WAITING for an in-progress sweep when the janitor is cancelled
# mid-sweep. A sweep is milliseconds of work; the bound only stops a wedged
# DB from holding shutdown — the sweep is then abandoned, not cancelled.
SWEEP_WIND_DOWN_S = 2.0


async def _sweep_once(data_dir: Path, older_than_s: float) -> None:
    conn = await connect(db_path(data_dir))
    try:
        await sweep_orphans(conn, data_dir, older_than_s=older_than_s)
    finally:
        await conn.close()


async def run_janitor(
    data_dir: Path,
    *,
    interval_s: float = JANITOR_INTERVAL_S,
    older_than_s: float = ORPHAN_TTL_S,
) -> None:
    """Sweep at startup, then every ``interval_s``; ends only by cancellation
    (a failed sweep is logged by type and the loop continues).

    Cancel-safe in the D8 sense: a cancel landing mid-sweep waits for the
    sweep to finish — up to ``SWEEP_WIND_DOWN_S``; one still running at the
    bound is abandoned to loop teardown, not cancelled — before the
    CancelledError propagates. Interrupting it would leave aiosqlite's
    connector thread resolving a future on a loop that is closing (the "Event
    loop is closed" thread death) and could strand a DELETE short of its
    commit."""
    while True:
        sweep = asyncio.ensure_future(_sweep_once(data_dir, older_than_s))
        try:
            await asyncio.shield(sweep)
        except asyncio.CancelledError:
            # wait(), not wait_for(): wait_for cancels the awaited task at
            # its timeout — the mid-sweep interruption the shield exists to
            # prevent (streamhub's wind-down waits the same way).
            done, _ = await asyncio.wait({sweep}, timeout=SWEEP_WIND_DOWN_S)
            if done and not sweep.cancelled():
                with contextlib.suppress(Exception):
                    sweep.result()  # retrieve a failure: not "never retrieved"
            raise
        except Exception as exc:  # noqa: BLE001 — one failed sweep must not end the hourly loop
            logger.warning("attachment janitor sweep failed: %s", type(exc).__name__)
        await asyncio.sleep(interval_s)
