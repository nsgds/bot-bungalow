"""Identity resolution: proxy-injected trusted headers, or the single-user bypass."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated

import aiosqlite
from fastapi import Depends, HTTPException, Request

from bungalow.config import Settings
from bungalow.db import DbConnection


@dataclass(frozen=True, slots=True)
class Identity:
    uid: str
    username: str
    is_admin: bool


def _resolve_headers(request: Request, settings: Settings) -> Identity:
    # Fail closed: no uid header, no user. A present-but-blank header is the
    # same as a missing one — a proxy misconfiguration must not mint identities.
    uid = (request.headers.get(settings.uid_header) or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="missing identity header")
    username = (request.headers.get(settings.username_header) or "").strip() or uid
    raw_groups = request.headers.get(settings.groups_header) or ""
    groups = {g.strip() for g in raw_groups.split(settings.groups_separator) if g.strip()}
    # An empty admin_group means NO group grants admin. Without both guards, a
    # set-but-empty BUNGALOW_ADMIN_GROUP would match the "" a groupless header
    # parses to — every authenticated user silently becomes admin.
    is_admin = (
        bool(settings.admin_group) and settings.admin_group in groups
    ) or uid in settings.admin_users
    return Identity(uid=uid, username=username, is_admin=is_admin)


async def _upsert_user(db: aiosqlite.Connection, identity: Identity) -> None:
    # is_seen_admin is a display cache; authorization never reads it back.
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    await db.execute(
        "INSERT INTO users (uid, username, is_seen_admin, last_seen)"
        " VALUES (?, ?, ?, ?)"
        " ON CONFLICT(uid) DO UPDATE SET"
        "   username = excluded.username,"
        "   is_seen_admin = excluded.is_seen_admin,"
        "   last_seen = excluded.last_seen",
        (identity.uid, identity.username, int(identity.is_admin), now),
    )
    await db.commit()


async def resolve_identity(request: Request, db: DbConnection) -> Identity:
    """Resolve the requesting user. Dependency of every /api route.

    Single-user mode (``settings.single_user`` is set): header auth is bypassed
    entirely; every request resolves to that user (uid == username ==
    ``single_user``) with ``is_admin=True``.

    Header mode (default): uid comes from ``settings.uid_header``. Missing or
    empty uid → ``HTTPException(401)`` — fail closed, no default user, no
    fallback. Username comes from ``settings.username_header``, defaulting to
    the uid when absent. Groups come from ``settings.groups_header``, split on
    ``settings.groups_separator``, whitespace-stripped, empties dropped.
    ``is_admin`` is true iff a NON-EMPTY ``settings.admin_group`` is among the
    groups or uid is in ``settings.admin_users`` (empty admin_group ⇒ no group
    grants admin) — evaluated from the live request headers every time, never
    from the DB (``users.is_seen_admin`` is a display cache only).

    Side effect (both modes, one shared code path): lazy upsert into ``users``
    — insert on first sight, otherwise refresh username, is_seen_admin, and
    last_seen (UTC ISO-8601). A rename never orphans data because all keys are
    the uid.
    """
    settings: Settings = request.app.state.settings
    if settings.single_user is not None:
        identity = Identity(uid=settings.single_user, username=settings.single_user, is_admin=True)
    else:
        identity = _resolve_headers(request, settings)
    await _upsert_user(db, identity)
    return identity


CurrentUser = Annotated[Identity, Depends(resolve_identity)]


async def require_admin(identity: CurrentUser) -> Identity:
    """Gate for /api/admin/*: return the identity, or ``HTTPException(403)``
    when ``identity.is_admin`` is false."""
    if not identity.is_admin:
        raise HTTPException(status_code=403, detail="admin only")
    return identity


AdminUser = Annotated[Identity, Depends(require_admin)]
