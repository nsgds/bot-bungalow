"""Per-user settings: colour scheme and the composer toggle defaults.

Server-side so devices agree; the client mirrors the scheme to localStorage
for first paint. ``GET`` answers the defaults when the user has no row and
does NOT create one — a row exists only once the user has chosen something.

No reasoning default here — a default cannot mean the same thing
across reasoning shapes, so a new conversation starts at its model's own
default level (``GET /api/models`` → ``reasoning.default``).
"""

import re
from datetime import UTC, datetime
from typing import Any

import aiosqlite
from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, StrictBool, field_validator

from bungalow.db import DbConnection
from bungalow.identity import CurrentUser

router = APIRouter(prefix="/api")

# A scheme id is a token the client maps onto its own list; membership is the
# client's business (an unknown id falls back to the default there), the
# server only keeps the column free of anything but a plain identifier.
SCHEME_ID_PATTERN = re.compile(r"[a-z][a-z0-9-]{0,31}")

DEFAULT_SETTINGS: dict[str, Any] = {
    "color_scheme": "lavender-light",
    "default_streaming": True,
}


class SettingsIn(BaseModel):
    """The FULL ``SettingsOut`` — every key required, strict booleans (a
    string "true" is a client bug, not a preference), nothing else: an
    unknown key (the retired ``default_reasoning`` and, since M5.2,
    ``default_long_response`` included) is a 422, not a silently ignored
    preference."""

    model_config = ConfigDict(extra="forbid")

    color_scheme: str
    default_streaming: StrictBool

    @field_validator("color_scheme")
    @classmethod
    def _scheme_id(cls, value: str) -> str:
        # fullmatch, not match against ^…$: "$" would accept a trailing newline.
        if not SCHEME_ID_PATTERN.fullmatch(value):
            raise ValueError("color_scheme must match [a-z][a-z0-9-]{0,31}")
        return value


def _settings_out(row: aiosqlite.Row) -> dict[str, Any]:
    return {
        "color_scheme": row["color_scheme"],
        "default_streaming": bool(row["default_streaming"]),
    }


@router.get("/settings")
async def get_settings(identity: CurrentUser, db: DbConnection) -> dict[str, Any]:
    """``SettingsOut`` ``{color_scheme, default_streaming}`` — ``DEFAULT_SETTINGS``
    when the user has no row (none is created)."""
    cursor = await db.execute("SELECT * FROM user_settings WHERE uid = ?", (identity.uid,))
    row = await cursor.fetchone()
    return dict(DEFAULT_SETTINGS) if row is None else _settings_out(row)


@router.put("/settings")
async def put_settings(body: SettingsIn, identity: CurrentUser, db: DbConnection) -> dict[str, Any]:
    """Upsert the requester's row from the full ``SettingsOut`` → the stored
    ``SettingsOut``. 422 on a missing or unknown key, a non-boolean toggle,
    or a ``color_scheme`` outside ``SCHEME_ID_PATTERN``."""
    await db.execute(
        "INSERT INTO user_settings (uid, color_scheme, default_streaming, updated_at)"
        " VALUES (?, ?, ?, ?)"
        " ON CONFLICT(uid) DO UPDATE SET"
        "   color_scheme = excluded.color_scheme,"
        "   default_streaming = excluded.default_streaming,"
        "   updated_at = excluded.updated_at",
        (
            identity.uid,
            body.color_scheme,
            int(body.default_streaming),
            datetime.now(UTC).isoformat(),
        ),
    )
    await db.commit()
    return body.model_dump()
