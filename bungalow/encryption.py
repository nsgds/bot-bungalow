"""Encrypted projects' server side: who may create one, the password work
(Argon2id, one at a time for the whole app), and the unlock cookie."""

import asyncio
import json
import time
import unicodedata
from collections import Counter, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import aiosqlite
from fastapi import HTTPException, Response

from bungalow import codec, crypto, keyring, keyscope
from bungalow.identity import Identity
from bungalow.log import logger

SETTING_KEY = "encrypted_projects"
MAX_COOKIES = 8
FAILURES_PER_MINUTE = 5

# Derivations one user may have waiting or running: the gate is app-wide, so
# one person's queue is everyone's wait.
DERIVATIONS_PER_USER = 4

_kdf_gate = asyncio.Semaphore(1)
_deriving: Counter[str] = Counter()
_failures: dict[tuple[str, str], deque[float]] = {}


async def may_encrypt(db: aiosqlite.Connection, identity: Identity) -> bool:
    if not identity.may_create_projects:
        return False
    cursor = await db.execute("SELECT value FROM app_settings WHERE key = ?", (SETTING_KEY,))
    row = await cursor.fetchone()
    if row is None:
        return False
    try:
        rule = json.loads(row[0])
    except ValueError:
        logger.warning("app_settings.%s ignored: not JSON", SETTING_KEY)
        return False
    if not isinstance(rule, dict):
        return False
    if rule.get("mode") == "all":
        return True
    uids = rule.get("uids")
    return rule.get("mode") == "allow" and isinstance(uids, list) and identity.uid in uids


def checked_password(value: object, field: str = "password") -> str:
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail={"error": "password_required", "field": field})
    if len(value) <= 4 * crypto.PASSWORD_MAX:  # a longer one is refused as it is
        value = unicodedata.normalize("NFC", value)
    if not crypto.PASSWORD_MIN <= len(value) <= crypto.PASSWORD_MAX:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "password_length",
                "field": field,
                "min": crypto.PASSWORD_MIN,
                "max": crypto.PASSWORD_MAX,
            },
        )
    return value


def _check_rate(uid: str, project_id: str) -> None:
    now = time.monotonic()
    recent = _failures.get((uid, project_id))
    if recent is None:
        return
    while recent and now - recent[0] > 60:
        recent.popleft()
    if len(recent) >= FAILURES_PER_MINUTE:
        retry = max(1, int(60 - (now - recent[0])) + 1)
        raise HTTPException(
            status_code=429,
            detail={"error": "too_many_attempts", "retry_after": retry},
            headers={"Retry-After": str(retry)},
        )


def _fail(uid: str, project_id: str) -> None:
    _failures.setdefault((uid, project_id), deque()).append(time.monotonic())
    if len(_failures) > 10_000:
        _failures.clear()


@asynccontextmanager
async def _derivation(uid: str) -> AsyncIterator[None]:
    """The user's place in the queue, then the gate."""
    if _deriving[uid] >= DERIVATIONS_PER_USER:
        raise HTTPException(
            status_code=429,
            detail={"error": "too_many_attempts", "retry_after": 5},
            headers={"Retry-After": "5"},
        )
    _deriving[uid] += 1
    try:
        async with _kdf_gate:
            yield
    finally:
        _deriving[uid] -= 1
        if not _deriving[uid]:
            del _deriving[uid]


async def new_wrap(uid: str, project_id: str, password: str, key: bytes) -> tuple[str, bytes]:
    params = crypto.KdfParams.fresh()
    async with _derivation(uid):
        kek = await asyncio.to_thread(crypto.derive_kek, password, params)
    return params.to_json(), crypto.wrap_key(kek, key, project_id)


async def open_wrap(uid: str, project_id: str, password: str, kdf: str, wrapped: bytes) -> bytes:
    """K for the right password; 429 past the failure limit, 403 for a wrong one."""
    _check_rate(uid, project_id)
    params = crypto.KdfParams.from_json(kdf)
    async with _derivation(uid):
        # Again, and the failure counted, before the next one derives: guesses
        # sent together are counted one by one.
        _check_rate(uid, project_id)
        kek = await asyncio.to_thread(crypto.derive_kek, password, params)
        try:
            return crypto.unwrap_key(kek, wrapped, project_id)
        except crypto.CryptoError:
            _fail(uid, project_id)
            raise wrong_password() from None


def wrong_password() -> HTTPException:
    return HTTPException(status_code=403, detail={"error": "wrong_password"})


# Per project since the start, bumped in the synchronous step that ends its
# unlocks for good (a password change, a delete). An unlock reads it before the
# row and compares it just before issuing, with no await between: one that read
# the old wrap sees it moved, or was issued before and is ended here.
_password_epoch: Counter[str] = Counter()


def password_epoch(project_id: str) -> int:
    return _password_epoch[project_id]


def end_unlocks(project_id: str) -> None:
    """After the commit that made them void: every unlock ends, and none
    under way can issue."""
    _password_epoch[project_id] += 1
    keyring.keyring.lock(project_id)


def forget_project(project_id: str) -> None:
    """A deleted project (its owner's delete, an admin's cleanup): its unlocks
    and its chains' keys go."""
    end_unlocks(project_id)
    keyring.drop_project_chains(project_id)
    codec.forget_project(project_id)


def _wall(monotonic_at: float) -> str:
    at = datetime.now(UTC) + timedelta(seconds=monotonic_at - time.monotonic())
    return at.isoformat().replace("+00:00", "Z")


def expiry_out(project_id: str, uid: str, cookie: str | None) -> dict[str, str | None]:
    ends = keyring.keyring.expiry(cookie, project_id, uid)
    if ends is None:
        return {"unlock_idle_at": None, "unlock_ends_at": None}
    return {"unlock_idle_at": _wall(ends[0]), "unlock_ends_at": _wall(ends[1])}


def issue(response: Response, project_id: str, uid: str, key: bytes) -> str:
    """Unlock for this browser: a new session and its cookie. The browser keeps
    at most ``MAX_COOKIES``; past that its least recently used unlock ends."""
    scope = keyring.current()
    others = {
        pid: cookie for pid, cookie in (scope.cookies if scope else {}).items() if pid != project_id
    }
    live = []
    for pid, cookie in others.items():
        ends = keyring.keyring.expiry(cookie, pid, uid)
        if ends is not None:
            live.append((ends[0], pid, cookie))
    live.sort()
    for _, pid, cookie in live[: max(0, len(live) - (MAX_COOKIES - 1))]:
        keyring.keyring.lock(pid, crypto.cookie_sid(cookie))
        response.headers.append("set-cookie", keyscope.clear_cookie(pid))
        if scope is not None:
            scope.stale.discard(pid)
    old = (scope.cookies if scope else {}).get(project_id)
    if old:
        try:
            keyring.keyring.lock(project_id, crypto.cookie_sid(old))
        except crypto.CryptoError:
            pass
    cookie = keyring.keyring.unlock(project_id, uid, key)
    response.headers.append("set-cookie", keyscope.set_cookie(project_id, cookie))
    if scope is not None:
        scope.stale.discard(project_id)
        scope.cookies[project_id] = cookie
    return cookie


def end_here(response: Response, project_id: str) -> None:
    response.headers.append("set-cookie", keyscope.clear_cookie(project_id))
    scope = keyring.current()
    if scope is not None:
        scope.stale.discard(project_id)
        scope.cookies.pop(project_id, None)
