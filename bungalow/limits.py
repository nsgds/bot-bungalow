"""Upload limits an admin may change at runtime (M8.7): the per-file byte
cap and the PDF page cap; since M9.2a also the project store's per-file cap,
per-person quota and low-disk floor; and the tool steps one reply in a
project chat may take, the file changes it may make and the messages it
may send to other chats; and the automatic replies between a project's
chats: how many one message of the user's may lead to (``hop_budget``, a
chain's budget when it starts) and how many run at once on the whole
server (``auto_cap``; 0 holds them all: one running finishes, nothing
starts). The environment
(``BUNGALOW_MAX_UPLOAD_MB``, ``BUNGALOW_PDF_MAX_PAGES``,
``BUNGALOW_PROJECT_FILE_MAX_MB``, ``BUNGALOW_PROJECT_QUOTA_MB``,
``BUNGALOW_MIN_FREE_DISK_MB``, ``BUNGALOW_MAX_TOOL_STEPS``,
``BUNGALOW_MAX_FILE_CHANGES``, ``BUNGALOW_MAX_MESSAGES``,
``BUNGALOW_HOP_BUDGET``, ``BUNGALOW_AUTO_CAP``) is the DEFAULT;
a row in ``app_settings`` overrides it; deleting the row falls back. Read per
request by the upload routes, so a change applies to the next upload with no
restart.

M8.8: each memory cap's CEILING follows the container's memory
(``bungalow.memory``), and the value in force is the saved value or the
default clamped to that ceiling — so a downsized container pulls a saved
100 MB down to what it can carry without touching the row, and an upsized
one lets it back up. A PUT above the current ceiling is refused. The disk
keys never touch memory (project bytes are streamed to disk), so their
ceiling is the hard cap, and so are the step limit's, the change
limit's and the message limit's (each read by each send, at its
pre-flight), and the two automatic ones' (the scheduler reads the cap at
every wake)."""

import shutil
from datetime import UTC, datetime
from typing import Any, Literal

import aiosqlite

from bungalow import memory
from bungalow.config import Settings
from bungalow.log import logger

LimitKey = Literal[
    "max_upload_mb",
    "pdf_max_pages",
    "project_file_max_mb",
    "project_quota_mb",
    "min_free_disk_mb",
    "max_tool_steps",
    "max_file_changes",
    "max_messages",
    "hop_budget",
    "auto_cap",
]
KEYS: tuple[str, ...] = (
    "max_upload_mb",
    "pdf_max_pages",
    "project_file_max_mb",
    "project_quota_mb",
    "min_free_disk_mb",
    "max_tool_steps",
    "max_file_changes",
    "max_messages",
    "hop_budget",
    "auto_cap",
)
# The keys whose ceiling follows the container's memory.
MEMORY_KEYS: tuple[str, ...] = ("max_upload_mb", "pdf_max_pages")

# key → (env default attribute on Settings, floor, hard cap). The floor and
# the hard cap bound what may ever be stored; the ceiling in force between
# them comes from memory (``ceilings``).
BOUNDS: dict[str, tuple[str, int, int]] = {
    "max_upload_mb": ("max_upload_mb", 1, 500),
    "pdf_max_pages": ("pdf_max_pages", 4, 200),
    # Past 100 GB an HTTP upload with no resume is unrealistic.
    "project_file_max_mb": ("project_file_max_mb", 1, 102400),
    "project_quota_mb": ("project_quota_mb", 1, 10485760),
    # What stays free for the rest of the host after the uploads in flight
    # are reserved (filestore.disk_ok).
    "min_free_disk_mb": ("min_free_disk_mb", 512, 1048576),
    # Each step buffers its deltas for replay and re-reads the history, so
    # the ceiling stays low; a turn makes at most this many plus one requests.
    "max_tool_steps": ("max_tool_steps", 1, 50),
    # A change is a new version or a new folder; each version is a whole
    # copy of a text file (1 MiB at most), so this bounds a runaway reply.
    "max_file_changes": ("max_file_changes", 1, 200),
    # Each message waits in another chat's window until its next reply, so
    # this bounds what one reply can put into the others.
    "max_messages": ("max_messages", 1, 64),
    # The automatic replies one message of the user's may lead to before
    # they pause for the user's go-ahead ("Allow" adds as many again).
    "hop_budget": ("hop_budget", 1, 100),
    # Automatic replies running at once on the whole server (one per
    # project whatever this says); every one shares the model with people.
    # 0 holds them all: one running finishes, the rest wait (``held``).
    "auto_cap": ("auto_cap", 0, 8),
}

MIB = 1024 * 1024
# The byte cap: an upload is read into memory and peaks at ~2× the body,
# beside two image decodes (~800 MB at the pixel cap) and two PDF renders;
# a sixteenth of the container leaves that room (128 MB at 2 GB).
UPLOAD_FRACTION = 16
# The page cap: a page is up to ~1 MB as JPEG, every page of the history is
# re-sent on every turn, ~3× in flight; one page per 64 MB of container
# (32 at 2 GB, 64 at 4 GB).
MIB_PER_PAGE = 64


# --- the memory envelope (M8.10) -------------------------------------------
# What the app can hold at once besides sends, from one deployment's
# measurements: the idle process; TRANSCODE_CONCURRENCY (2) image decodes
# at ~4× the RGBA buffer at attachments.MAX_IMAGE_PIXELS; RENDER_CONCURRENCY
# (2) PDF render children (~130 MB RSS each, under a 512 MB address-space
# limit); and UPLOAD_CONCURRENCY bodies being read at ~2× their size, at
# the upload cap in force. The send budget is what is left, so the four
# gates draw on ONE number instead of each assuming the whole container.
UPLOAD_CONCURRENCY = 4
UPLOAD_READ_FACTOR = 2
IDLE_BYTES = 100 * MIB
DECODE_ENVELOPE_BYTES = 2 * 400 * MIB
RENDER_ENVELOPE_BYTES = 2 * 160 * MIB
# One password derivation at a time (bungalow.encryption), Argon2id's memory.
KDF_ENVELOPE_BYTES = 256 * MIB
# Below this the envelope does not fit: sends are starved, and the startup
# warning says so.
SEND_BUDGET_FLOOR_BYTES = 64 * MIB
# Stored image bytes → weighed bytes for the send gate: the measured peak of
# one send over its stored bytes (1.7× with the body encoded part by part:
# the data URLs in the assembled history, one part's JSON in flight, the
# file cache of the reads), rounded up with margin (see sendgate.py).
WEIGHT_FACTOR = 3


def fixed_envelope(upload_mb: int) -> int:
    return (
        IDLE_BYTES
        + DECODE_ENVELOPE_BYTES
        + RENDER_ENVELOPE_BYTES
        + KDF_ENVELOPE_BYTES
        + upload_mb * MIB * UPLOAD_READ_FACTOR * UPLOAD_CONCURRENCY
    )


def send_budget(limit_bytes: int, upload_mb: int) -> int:
    """What sends may hold at once: the container less the fixed envelope,
    never below the floor (which then means "the envelope does not fit")."""
    return max(SEND_BUDGET_FLOOR_BYTES, limit_bytes - fixed_envelope(upload_mb))


def envelope_fits(limit_bytes: int, upload_mb: int) -> bool:
    return limit_bytes - fixed_envelope(upload_mb) >= SEND_BUDGET_FLOOR_BYTES


# The upload cap in force, remembered by ``effective`` (every upload and
# admin read refreshes it; main.py primes it at startup) so the send gate
# can reckon its budget without a database read. Unknown yet: assume the
# ceiling, the conservative answer.
_upload_mb_in_force: int | None = None
# Bumped by every write: a read that began before a write must not put the
# pre-write cap back into the cache one await after the write refreshed it.
_writes = 0


def upload_mb_in_force(limit_bytes: int) -> int:
    if _upload_mb_in_force is not None:
        return _upload_mb_in_force
    return ceilings(limit_bytes)["max_upload_mb"]


# With no floor set: 20 GB, or a tenth of a disk too small to spare that.
FREE_DISK_DEFAULT_MB = 20480
FREE_DISK_SHARE = 10


def default_of(settings: Settings, key: str) -> int:
    value = getattr(settings, BOUNDS[key][0])
    if value is None:  # min_free_disk_mb alone has no fixed default
        try:
            total = shutil.disk_usage(settings.data_dir).total // MIB
        except OSError:
            return FREE_DISK_DEFAULT_MB
        return max(BOUNDS[key][1], min(FREE_DISK_DEFAULT_MB, total // FREE_DISK_SHARE))
    return int(value)


def ceilings(limit_bytes: int) -> dict[str, int]:
    """The most each memory cap may be at this container size, within its bounds."""
    out: dict[str, int] = {}
    for key in MEMORY_KEYS:
        _, floor, hard_cap = BOUNDS[key]
        if key == "max_upload_mb":
            derived = limit_bytes // UPLOAD_FRACTION // MIB
        else:
            derived = limit_bytes // MIB // MIB_PER_PAGE
        out[key] = max(floor, min(hard_cap, derived))
    return out


def ceiling_of(key: str, tops: dict[str, int]) -> int:
    """``key``'s ceiling: from ``ceilings`` for a memory key, else its hard cap."""
    return tops.get(key, BOUNDS[key][2])


async def stored(db: aiosqlite.Connection) -> dict[str, int]:
    """The admin overrides on file, parsed; a value that fails to parse or
    falls outside the floor–hard-cap bounds is ignored (and logged)."""
    placeholders = ",".join("?" * len(KEYS))
    cursor = await db.execute(
        f"SELECT key, value FROM app_settings WHERE key IN ({placeholders})", KEYS
    )
    result: dict[str, int] = {}
    for row in await cursor.fetchall():
        try:
            value = int(row["value"])
        except (TypeError, ValueError):
            logger.warning("app_settings.%s ignored: not an integer", row["key"])
            continue
        _, low, high = BOUNDS[row["key"]]
        if low <= value <= high:
            result[row["key"]] = value
        else:
            logger.warning(
                "app_settings.%s ignored: %d outside %d–%d", row["key"], value, low, high
            )
    return result


_clamp_logged: set[tuple[str, int, int]] = set()


async def effective(db: aiosqlite.Connection, settings: Settings) -> dict[str, Any]:
    """``{limits: {key: {value, saved, default, floor, ceiling, source, clamped}},
    memory: {limit_bytes, source, send_budget_bytes, max_image_bytes}}`` —
    ``value`` is what applies: the saved override (``source: "admin"``) or
    the env default (``"env"``), held between the key's floor and its
    ceiling — the container's memory for the upload caps, the hard cap for
    the rest (``clamped`` says when). Only an env default can be out of
    bounds: a saved value is checked on PUT. ``send_budget_bytes`` is what the
    send gate has left after the envelope at the upload cap in force, and
    ``max_image_bytes`` the most stored image bytes one conversation may
    carry into a send (the budget over ``WEIGHT_FACTOR``)."""
    writes_before = _writes
    overrides = await stored(db)
    limit, mem_source = memory.limit_bytes()
    tops = ceilings(limit)
    out: dict[str, Any] = {}
    for key in KEYS:
        default = default_of(settings, key)
        saved = overrides.get(key)
        wanted = saved if saved is not None else default
        floor = BOUNDS[key][1]
        ceiling = ceiling_of(key, tops)
        value = max(floor, min(wanted, ceiling))
        clamped = value != wanted
        if clamped and (key, wanted, value) not in _clamp_logged:
            _clamp_logged.add((key, wanted, value))
            if value > wanted:
                logger.warning("limit %s: %d raised to its floor %d", key, wanted, value)
            elif key in MEMORY_KEYS:
                logger.warning(
                    "limit %s: %d clamped to %d by the container's memory (%d MiB)",
                    key, wanted, value, limit // MIB,
                )
            else:
                logger.warning("limit %s: %d clamped to its most allowed %d", key, wanted, value)
        out[key] = {
            "value": value,
            "saved": saved,
            "default": default,
            "floor": floor,
            "ceiling": ceiling,
            "source": "admin" if saved is not None else "env",
            "clamped": clamped,
        }
    global _upload_mb_in_force
    if writes_before == _writes:
        _upload_mb_in_force = out["max_upload_mb"]["value"]
    budget = send_budget(limit, out["max_upload_mb"]["value"])
    return {
        "limits": out,
        "memory": {
            "limit_bytes": limit,
            "source": mem_source,
            "send_budget_bytes": budget,
            "max_image_bytes": budget // WEIGHT_FACTOR,
        },
    }


async def in_force(db: aiosqlite.Connection, settings: Settings) -> dict[str, int]:
    """Just the values that apply, for the upload routes and the send."""
    report = await effective(db, settings)
    return {key: report["limits"][key]["value"] for key in KEYS}


async def write(db: aiosqlite.Connection, changes: dict[str, int | None]) -> None:
    """Upsert each given key; ``None`` deletes the override. Commits."""
    global _writes
    _writes += 1
    now = datetime.now(UTC).isoformat()
    for key, value in changes.items():
        if value is None:
            await db.execute("DELETE FROM app_settings WHERE key = ?", (key,))
        else:
            await db.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " updated_at = excluded.updated_at",
                (key, str(value), now),
            )
    await db.commit()
