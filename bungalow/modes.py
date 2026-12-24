"""Which modes are on. Simple Mode always is; Project Mode is the
``project_mode`` row in ``app_settings``, ``on`` or ``off``, written by the
admin switch (``PUT /api/admin/modes``). No row, or any other value, reads
as off: a new install starts with Simple Mode only, and off hides and
refuses everything project-related while deleting nothing, so failing that
way is safe. There is no environment default. The row is read on every
request that needs it (one primary-key lookup, nothing to invalidate).

While off: every route on the project and file routers answers 403
``project_mode_off`` (``require_project_mode``, a router-level dependency);
so do a project chat's routes and its attachments (the callers check
``project_on`` after their ownership 404). Work already running is never
stopped, and the switch rewrites no data."""

from datetime import UTC, datetime

import aiosqlite
from fastapi import HTTPException

from bungalow.db import DbConnection
from bungalow.identity import CurrentUser
from bungalow.log import logger

PROJECT_KEY = "project_mode"
OFF_ERROR = "project_mode_off"
OFF_MESSAGE = "Project Mode is turned off."

# Unreadable values already warned about: once each, not once per request.
_warned: set[str] = set()


async def project_on(db: aiosqlite.Connection) -> bool:
    # The cursor is closed on the way out: a streamed upload holds this
    # connection for the whole body.
    async with db.execute(
        "SELECT value FROM app_settings WHERE key = ?", (PROJECT_KEY,)
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return False
    value = row[0]
    if value == "on":
        return True
    if value != "off" and value not in _warned:
        _warned.add(value)
        logger.warning("app_settings.%s %r is neither on nor off: read as off", PROJECT_KEY, value)
    return False


async def current(db: aiosqlite.Connection) -> dict[str, bool]:
    """``{project}``, the shape ``/api/me`` and the admin routes serve."""
    return {"project": await project_on(db)}


async def write_project(db: aiosqlite.Connection, on: bool) -> None:
    """Upsert the row. Commits."""
    await db.execute(
        "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
        " updated_at = excluded.updated_at",
        (PROJECT_KEY, "on" if on else "off", datetime.now(UTC).isoformat()),
    )
    await db.commit()


def refusal() -> HTTPException:
    return HTTPException(status_code=403, detail={"error": OFF_ERROR, "message": OFF_MESSAGE})


async def require_project_mode(identity: CurrentUser, db: DbConnection) -> None:
    """Router-level dependency: 403 ``project_mode_off`` while off. After
    identity (a 401 stays a 401) and before any ownership check — the flag
    is app-wide, so answering first reveals nothing."""
    if not await project_on(db):
        raise refusal()
