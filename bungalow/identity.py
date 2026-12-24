"""Identity resolution: proxy-injected trusted headers, or the single-user bypass.

An opt-in proxy shared secret in front of the header read. The headers
are trusted unconditionally by design — the proxy strips client copies and
injects its own — so the whole protection against forgery is that nothing
but the proxy can reach the app. A deployment that cannot guarantee that
(this app on a docker network shared with other services, say) sets
``BUNGALOW_PROXY_SECRET`` and has the proxy inject it; a request without the
matching value is refused before any identity header is looked at, and
nothing is written for it. It closes the direct-reach path ONLY: a proxy
that fails to strip client copies of the identity headers still lets a
logged-in user claim another identity, because the proxy adds the secret to
that request too. The value is compared in constant time and never logged.
"""

import hmac
import sqlite3
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated

import aiosqlite
from fastapi import Depends, FastAPI, HTTPException, Request

from bungalow import keyring, keyscope
from bungalow.config import Settings
from bungalow.db import DbConnection
from bungalow.log import logger


@dataclass(frozen=True, slots=True)
class Identity:
    uid: str
    username: str
    is_admin: bool
    may_create_projects: bool = True


def _require_proxy_secret(request: Request, settings: Settings) -> None:
    """Refuse (401) a header-mode request that does not carry the configured
    proxy secret. A no-op when none is configured. The detail names the
    rule, never the expected value; the header is not logged."""
    expected = settings.proxy_secret
    # `not`, not `is None`: load_settings already maps empty to None, but a
    # Settings built directly with "" must read as OFF too, never as
    # "require an empty header".
    if not expected:
        return
    supplied = request.headers.get(settings.proxy_secret_header)
    if supplied is None:
        raise HTTPException(status_code=401, detail="missing proxy secret")
    # Compared as bytes, in either reading, each in constant time.
    readings = [supplied.encode("utf-8"), _reread(supplied).encode("utf-8")]
    matched = [hmac.compare_digest(given, expected.encode("utf-8")) for given in readings]
    if not any(matched):
        raise HTTPException(status_code=401, detail="proxy secret mismatch")


def _reread(value: str) -> str:
    """A header's text: its bytes come decoded as Latin-1, and a proxy sends
    UTF-8. Bytes that aren't UTF-8 stay as they were read."""
    try:
        return value.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return value


def _resolve_headers(request: Request, settings: Settings) -> Identity:
    # Fail closed: no uid header, no user. A present-but-blank header is the
    # same as a missing one — a proxy misconfiguration must not mint identities.
    uid = (request.headers.get(settings.uid_header) or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="missing identity header")
    # The uid is the key of everything a person has, stored as it was first
    # read: read anew, it would be someone without any of it.
    username = _reread(request.headers.get(settings.username_header) or "").strip() or _reread(uid)
    raw_groups = _reread(request.headers.get(settings.groups_header) or "")
    groups = {g.strip() for g in raw_groups.split(settings.groups_separator) if g.strip()}
    # An empty admin_group means NO group grants admin. Without both guards, a
    # set-but-empty BUNGALOW_ADMIN_GROUP would match the "" a groupless header
    # parses to — every authenticated user silently becomes admin.
    is_admin = (
        bool(settings.admin_group) and settings.admin_group in groups
    ) or not {uid, _reread(uid)}.isdisjoint(settings.admin_users)
    # Empty means everyone, like every empty-string setting.
    may_create_projects = not settings.projects_group or settings.projects_group in groups
    return Identity(
        uid=uid, username=username, is_admin=is_admin, may_create_projects=may_create_projects
    )


# How often a person's ``last_seen`` is written: it is read in days.
SEEN_EVERY_S = 60.0


async def _note_user(app: FastAPI, db: aiosqlite.Connection, identity: Identity) -> None:
    """The person's row, at their first request since the start, when their
    name or admin flag changed, else once a minute. A write that fails is
    never the request's: reading needs none, and a write of its own says so."""
    seen: dict[str, tuple[str, bool, float]] = app.state.people_seen
    now = time.monotonic()
    last = seen.get(identity.uid)
    if (
        last is not None
        and last[:2] == (identity.username, identity.is_admin)
        and now - last[2] < SEEN_EVERY_S
    ):
        return
    try:
        await _upsert_user(db, identity)
    except sqlite3.OperationalError as exc:
        with suppress(sqlite3.Error):
            await db.rollback()
        if now - app.state.people_unwritten > SEEN_EVERY_S:
            app.state.people_unwritten = now
            logger.error("last_seen not written: %s", getattr(exc, "sqlite_errorname", "?"))
        return
    seen[identity.uid] = (identity.username, identity.is_admin, now)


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

    Header mode (default): with ``settings.proxy_secret`` set, the
    request must first carry it in ``settings.proxy_secret_header`` —
    missing or mismatched → ``HTTPException(401)`` before any identity header
    is read, and no upsert. Then uid comes from ``settings.uid_header``.
    Missing or empty uid → ``HTTPException(401)`` — fail closed, no default
    user, no fallback. Username comes from ``settings.username_header``, defaulting to
    the uid when absent. Groups come from ``settings.groups_header``, split on
    ``settings.groups_separator``, whitespace-stripped, empties dropped.
    ``is_admin`` is true iff a NON-EMPTY ``settings.admin_group`` is among the
    groups or uid is in ``settings.admin_users`` (empty admin_group ⇒ no group
    grants admin) — evaluated from the live request headers every time, never
    from the DB (``users.is_seen_admin`` is a display cache only).
    ``may_create_projects`` is true when ``settings.projects_group`` is empty
    or among the groups (always true in single-user mode).

    Side effect (both modes, one shared code path): lazy upsert into ``users``
    — insert on first sight, otherwise refresh username, is_seen_admin, and
    last_seen (UTC ISO-8601), the last at most once a minute
    (``_note_user``). A rename never orphans data because all keys are the
    uid.
    """
    settings: Settings = request.app.state.settings
    if settings.single_user is not None:
        identity = Identity(uid=settings.single_user, username=settings.single_user, is_admin=True)
    else:
        _require_proxy_secret(request, settings)
        identity = _resolve_headers(request, settings)
    await _note_user(request.app, db, identity)
    keyring.bind(
        identity.uid,
        request.cookies,
        refresh=keyscope.refreshes(request.headers.get(keyscope.BACKGROUND_HEADER)),
    )
    return identity


CurrentUser = Annotated[Identity, Depends(resolve_identity)]


async def require_admin(identity: CurrentUser) -> Identity:
    """Gate for /api/admin/*: return the identity, or ``HTTPException(403)``
    when ``identity.is_admin`` is false."""
    if not identity.is_admin:
        raise HTTPException(status_code=403, detail="admin only")
    return identity


AdminUser = Annotated[Identity, Depends(require_admin)]
