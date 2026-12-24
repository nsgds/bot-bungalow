"""The admin's disk page as arithmetic over the database: each person's space
by mode (sizes only), and what an inactivity cleanup selects and frees.
``routes.admin_disk`` is the HTTP surface; deleting is ``bungalow.deletion``.

Only rows that own a file count (``stored_path`` NOT NULL: a row pointing at
a project file version owns no bytes), and every byte lands in exactly one
column. Simple Mode: attachment files linked to a Simple chat, and uploads
not sent yet whichever chat they came from. Project Mode: the person's blobs
(the quota figure: identical bytes once) and the attachment files in their
project chats.

Interaction: a chat's ``conversations.updated_at``, a project's
``projects.LAST_ACTIVE``; neither ever moves backwards, so the set selected
at a fixed cutoff can only shrink. Both are written as
``datetime.now(UTC).isoformat()`` — no fraction at a whole second, always
``+00:00`` — and a cutoff is always compared in ``isoformat(timespec=
"microseconds")`` UTC form: a missing fraction sorts before any fraction,
so the string comparison is exact.
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import aiosqlite

from bungalow.db import db_path
from bungalow.projects import LAST_ACTIVE

Mode = Literal["simple", "project"]
UIDS_MAX = 500
DAYS_MAX = 3650
# A cleanup's cutoff is at least this old: nothing touched today goes.
CUTOFF_MIN_AGE = timedelta(hours=24)


def cutoff_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def cutoff_for(days: int, now: datetime | None = None) -> str:
    """No interaction in at least ``days`` days: at or before this."""
    return cutoff_iso((now or datetime.now(UTC)) - timedelta(days=days))


def pinned_cutoff(raw: str, now: datetime | None = None) -> str:
    """The cutoff a confirm carries back, re-formatted — the only form ever
    compared. ``ValueError`` unless it parses to a timezone-aware instant at
    least ``CUTOFF_MIN_AGE`` old."""
    moment = datetime.fromisoformat(raw)
    if moment.utcoffset() is None:
        raise ValueError("the cutoff needs a timezone")
    try:
        pinned = cutoff_iso(moment)
    except OverflowError:
        raise ValueError("the cutoff is out of range") from None
    if moment > (now or datetime.now(UTC)) - CUTOFF_MIN_AGE:
        raise ValueError("the cutoff must be at least 24 hours old")
    return pinned


def database_bytes(data_dir: Path) -> int:
    """The database file and its write-ahead log (a missing one is 0)."""
    total = 0
    path = db_path(data_dir)
    for candidate in (path, path.with_name(path.name + "-wal")):
        try:
            total += candidate.stat().st_size
        except FileNotFoundError:
            continue
    return total


_PEOPLE = (
    "WITH simple AS ("
    "   SELECT a.user_uid AS uid, SUM(a.size) AS bytes FROM attachments a"
    "   LEFT JOIN messages m ON m.id = a.message_id"
    "   LEFT JOIN conversations c ON c.id = m.conversation_id"
    "   WHERE a.stored_path IS NOT NULL AND (a.message_id IS NULL OR c.project_id IS NULL)"
    "   GROUP BY a.user_uid),"
    " in_projects AS ("
    "   SELECT a.user_uid AS uid, SUM(a.size) AS bytes FROM attachments a"
    "   JOIN messages m ON m.id = a.message_id JOIN conversations c ON c.id = m.conversation_id"
    "   WHERE a.stored_path IS NOT NULL AND c.project_id IS NOT NULL"
    "   GROUP BY a.user_uid),"
    " blobs AS (SELECT owner_uid AS uid, SUM(size) AS bytes FROM file_blobs GROUP BY owner_uid),"
    " holders AS ("
    "   SELECT user_uid AS uid FROM attachments WHERE stored_path IS NOT NULL"
    "   UNION SELECT user_uid FROM conversations"
    "   UNION SELECT owner_uid FROM projects"
    "   UNION SELECT owner_uid FROM file_blobs)"
    " SELECT u.uid, u.username, COALESCE(s.bytes, 0),"
    " COALESCE(p.bytes, 0) + COALESCE(b.bytes, 0)"
    " FROM users u JOIN holders h ON h.uid = u.uid"
    " LEFT JOIN simple s ON s.uid = u.uid"
    " LEFT JOIN in_projects p ON p.uid = u.uid"
    " LEFT JOIN blobs b ON b.uid = u.uid"
)


async def people(conn: aiosqlite.Connection) -> tuple[list[dict[str, Any]], int]:
    """``([{uid, username, simple_bytes, project_bytes}], others)``: everyone
    holding a stored attachment file, a chat, a project or a blob, largest
    total first (then username, then uid), and how many other people there
    are."""
    async with conn.execute(_PEOPLE) as cursor:
        listed = [
            {"uid": row[0], "username": row[1], "simple_bytes": row[2], "project_bytes": row[3]}
            for row in await cursor.fetchall()
        ]
    listed.sort(key=lambda p: (-(p["simple_bytes"] + p["project_bytes"]), p["username"], p["uid"]))
    async with conn.execute("SELECT COUNT(*) FROM users") as cursor:
        everyone = (await cursor.fetchone())[0]
    return listed, everyone - len(listed)


def _marks(count: int) -> str:
    return ",".join("?" * count)


def idle_chats_sql(uids: int, ids: int = 0) -> str:
    """The idle Simple chats of ``uids`` people as ``(id, uid)``, parameters
    the uids then the cutoff, then ``ids`` chat ids to narrow to — the one
    definition the preview, the run's selection and its re-check share."""
    narrow = f" AND c.id IN ({_marks(ids)})" if ids else ""
    return (
        "SELECT c.id, c.user_uid FROM conversations c"
        f" WHERE c.user_uid IN ({_marks(uids)}) AND c.project_id IS NULL"
        f" AND c.updated_at <= ?{narrow}"
    )


def idle_projects_sql(uids: int, ids: int = 0) -> str:
    """``idle_chats_sql`` for projects, by ``LAST_ACTIVE``; parameters the
    uids, then the ids, then the cutoff."""
    narrow = f" AND p.id IN ({_marks(ids)})" if ids else ""
    return (
        "SELECT p.id, p.owner_uid FROM projects p"
        " LEFT JOIN conversations c ON c.project_id = p.id"
        f" WHERE p.owner_uid IN ({_marks(uids)}){narrow}"
        f" GROUP BY p.id HAVING {LAST_ACTIVE} <= ?"
    )


async def idle(
    conn: aiosqlite.Connection,
    mode: Mode,
    uids: Sequence[str],
    cutoff: str,
    ids: Sequence[str] = (),
) -> list[tuple[str, str]]:
    """The chats (``simple``) or projects (``project``) of ``uids`` with no
    interaction since ``cutoff`` (at or before it), as ``(id, uid)`` in a
    stable order; narrowed to ``ids`` when given."""
    if mode == "simple":
        sql = idle_chats_sql(len(uids), len(ids))
        params: tuple[Any, ...] = (*uids, cutoff, *ids)
    else:
        sql = idle_projects_sql(len(uids), len(ids))
        params = (*uids, *ids, cutoff)
    async with conn.execute(f"{sql} ORDER BY 2, 1", params) as cursor:
        return [(row[0], row[1]) for row in await cursor.fetchall()]


async def freed_bytes(
    conn: aiosqlite.Connection, mode: Mode, uids: Sequence[str], cutoff: str
) -> int:
    """What deleting the idle set frees on disk, previews left out. Simple:
    the matched chats' attachment files. Project: the matched projects'
    chats' attachment files, plus each person's blobs that a version inside
    their matched set references and no version outside it does — over the
    whole set, never project by project, so a blob two doomed projects
    share counts once and one a kept project shares doesn't count. Hidden
    and detached versions carry their project, so they count too."""
    if mode == "simple":
        sql = (
            f"WITH doomed AS ({idle_chats_sql(len(uids))})"
            " SELECT COALESCE(SUM(a.size), 0) FROM attachments a"
            " JOIN messages m ON m.id = a.message_id"
            " WHERE a.stored_path IS NOT NULL"
            " AND m.conversation_id IN (SELECT id FROM doomed)"
        )
    else:
        # Blobs are per person and a version's owner is its project's, so
        # over every selected person's doomed projects at once this is still
        # each person's own set.
        sql = (
            f"WITH doomed AS (SELECT id FROM ({idle_projects_sql(len(uids))}))"
            " SELECT (SELECT COALESCE(SUM(a.size), 0) FROM attachments a"
            "   JOIN messages m ON m.id = a.message_id"
            "   JOIN conversations c ON c.id = m.conversation_id"
            "   WHERE a.stored_path IS NOT NULL AND c.project_id IN (SELECT id FROM doomed))"
            " + (SELECT COALESCE(SUM(b.size), 0) FROM file_blobs b"
            "   WHERE EXISTS (SELECT 1 FROM project_file_versions v"
            "     WHERE v.owner_uid = b.owner_uid AND v.blob_id = b.id"
            "     AND v.project_id IN (SELECT id FROM doomed))"
            "   AND NOT EXISTS (SELECT 1 FROM project_file_versions w"
            "     WHERE w.owner_uid = b.owner_uid AND w.blob_id = b.id"
            "     AND w.project_id NOT IN (SELECT id FROM doomed)))"
        )
    async with conn.execute(sql, (*uids, cutoff)) as cursor:
        return int((await cursor.fetchone())[0])


async def preview(
    conn: aiosqlite.Connection, mode: Mode, uids: Sequence[str], cutoff: str
) -> dict[str, Any]:
    """``{cutoff, count, bytes, uids_matched}``: the idle set at ``cutoff``,
    what it frees, and the selected people with a match in the people
    table's order. Work in use right now is included; the run skips it."""
    matched = await idle(conn, mode, uids, cutoff)
    owners = {uid for _, uid in matched}
    listed, _ = await people(conn) if owners else ([], 0)
    return {
        "cutoff": cutoff,
        "count": len(matched),
        "bytes": await freed_bytes(conn, mode, uids, cutoff) if matched else 0,
        "uids_matched": [person["uid"] for person in listed if person["uid"] in owners],
    }
