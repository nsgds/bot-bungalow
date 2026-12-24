"""The only place project keys live, and only while a project is unlocked.

An unlock session holds a random secret S; the browser's cookie holds K sealed
under S. Neither half decrypts anything alone. A lease is K, unsealed for one
request or one generation, in a buffer zeroed when its last holder lets go.
Everything here is process memory: a restart locks every project.
"""

import asyncio
import contextvars
import os
import time
from collections.abc import Callable, Coroutine, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from bungalow import crypto

IDLE_SECONDS = 2 * 3600
ABSOLUTE_SECONDS = 12 * 3600
PER_PROJECT = 4
PER_USER = 16


class ProjectLocked(Exception):
    def __init__(self, project_id: str):
        super().__init__(project_id)
        self.project_id = project_id


@dataclass
class Session:
    sid: bytes
    project_id: str
    uid: str
    secret: bytes
    created: float
    last_used: float


@dataclass
class Lease:
    project_id: str
    key: bytearray
    refs: int = 1
    origin: tuple[str, bytes] | None = field(default=None, repr=False)
    _zeroed: bool = field(default=False, repr=False)

    def retain(self) -> "Lease":
        if self._zeroed:
            raise ProjectLocked(self.project_id)
        self.refs += 1
        return self

    def release(self) -> None:
        self.refs -= 1
        if self.refs <= 0 and not self._zeroed:
            for i in range(len(self.key)):
                self.key[i] = 0
            self._zeroed = True

    @property
    def live(self) -> bool:
        return not self._zeroed


COOKIE_PREFIX = "__Host-bk_"


@dataclass
class Scope:
    """One request's (or one detached task's) keys. A request's scope may lease
    from its cookies on demand; a carried task's holds only what it was given."""

    uid: str | None = None
    cookies: dict[str, str] = field(default_factory=dict)
    refresh: bool = True
    leases: dict[str, Lease] = field(default_factory=dict)
    stale: set[str] = field(default_factory=set)
    closed: bool = False

    def close(self) -> None:
        for lease in self.leases.values():
            lease.release()
        self.leases.clear()
        self.cookies = {}
        self.uid = None
        self.closed = True


_scope: contextvars.ContextVar[Scope | None] = contextvars.ContextVar("bungalow_keys", default=None)


class Keyring:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._sessions: dict[bytes, Session] = {}

    def _expired(self, s: Session, now: float) -> bool:
        return now - s.last_used > IDLE_SECONDS or now - s.created > ABSOLUTE_SECONDS

    def sweep(self) -> None:
        now = self._clock()
        for sid in [sid for sid, s in self._sessions.items() if self._expired(s, now)]:
            del self._sessions[sid]

    def unlock(self, project_id: str, uid: str, key: bytes) -> str:
        """A new unlock session; returns the cookie value."""
        self.sweep()
        self._evict(lambda s: s.project_id == project_id, PER_PROJECT - 1)
        self._evict(lambda s: s.uid == uid, PER_USER - 1)
        now = self._clock()
        sid = os.urandom(crypto.SID_BYTES)
        secret = os.urandom(32)
        self._sessions[sid] = Session(sid, project_id, uid, secret, now, now)
        return crypto.seal_cookie(secret, key, project_id, uid, sid)

    def _evict(self, match: Callable[[Session], bool], keep: int) -> None:
        mine = sorted((s for s in self._sessions.values() if match(s)), key=lambda s: s.last_used)
        for s in mine[: max(0, len(mine) - keep)]:
            del self._sessions[s.sid]

    def lease(
        self, project_id: str, uid: str, cookie: str | None, *, refresh: bool = True
    ) -> Lease | None:
        """K for this cookie, or None when it is missing, stale or not this user's."""
        self.sweep()
        if not cookie:
            return None
        try:
            sid = crypto.cookie_sid(cookie)
        except crypto.CryptoError:
            return None
        s = self._sessions.get(sid)
        now = self._clock()
        if s is None or s.project_id != project_id or s.uid != uid:
            return None
        if self._expired(s, now):
            del self._sessions[sid]
            return None
        try:
            key = crypto.open_cookie(s.secret, cookie, project_id, uid)
        except crypto.CryptoError:
            return None
        if refresh:
            s.last_used = now
        return Lease(project_id, bytearray(key), origin=(uid, sid))

    def lock(self, project_id: str, sid: bytes | None = None) -> None:
        """Drop the project's sessions: one (this browser) or all of them."""
        for s in list(self._sessions.values()):
            if s.project_id == project_id and (sid is None or s.sid == sid):
                del self._sessions[s.sid]

    def expiry(self, cookie: str | None, project_id: str, uid: str) -> tuple[float, float] | None:
        """When this browser's unlock ends (monotonic): from idleness, and at the cap."""
        if not cookie:
            return None
        try:
            s = self._sessions.get(crypto.cookie_sid(cookie))
        except crypto.CryptoError:
            return None
        if s is None or s.project_id != project_id or s.uid != uid:
            return None
        if self._expired(s, self._clock()):
            return None
        return s.last_used + IDLE_SECONDS, s.created + ABSOLUTE_SECONDS

    def session_alive(self, origin: tuple[str, bytes] | None) -> bool:
        """The unlock a lease came from still stands (no refresh)."""
        if origin is None:
            return False
        s = self._sessions.get(origin[1])
        return s is not None and s.uid == origin[0] and not self._expired(s, self._clock())

    def alive(self, project_id: str, uid: str, cookie: str | None) -> bool:
        """This browser's unlock still stands (no refresh)."""
        return self.expiry(cookie, project_id, uid) is not None

    def session_count(self) -> int:
        return len(self._sessions)


keyring = Keyring()

SWEEP_SECONDS = 60


async def run_sweeper(interval: float = SWEEP_SECONDS) -> None:
    """Ends expired sessions on a quiet server too; ends only by cancellation."""
    while True:
        keyring.sweep()
        await asyncio.sleep(interval)


def open_scope() -> contextvars.Token[Scope | None]:
    return _scope.set(Scope())


def close_scope(token: contextvars.Token[Scope | None]) -> Scope | None:
    scope = _scope.get()
    if scope is not None:
        scope.close()
    _scope.reset(token)
    return scope


def current() -> Scope | None:
    return _scope.get()


def bind(uid: str, cookies: dict[str, str], *, refresh: bool) -> None:
    """Called once the request's user is known: its key cookies become usable."""
    scope = _scope.get()
    if scope is None:
        return
    scope.uid = uid
    scope.refresh = refresh
    scope.cookies = {
        name[len(COOKIE_PREFIX) :]: value
        for name, value in cookies.items()
        if name.startswith(COOKIE_PREFIX) and len(name) > len(COOKIE_PREFIX)
    }


def _scope_or_new() -> Scope:
    scope = _scope.get()
    if scope is None:
        scope = Scope()
        _scope.set(scope)
    return scope


def hold(lease: Lease) -> None:
    """Make K usable for the rest of this scope (and tasks it carries)."""
    scope = _scope_or_new()
    old = scope.leases.get(lease.project_id)
    scope.leases[lease.project_id] = lease
    if old is not None and old is not lease:
        old.release()


def _find(project_id: str) -> Lease | None:
    scope = _scope.get()
    if scope is None or scope.closed:
        return None
    lease = scope.leases.get(project_id)
    if lease is not None:
        return lease if lease.live else None
    cookie = scope.cookies.get(project_id)
    if scope.uid is None or cookie is None:
        return None
    lease = keyring.lease(project_id, scope.uid, cookie, refresh=scope.refresh)
    if lease is None:
        scope.stale.add(project_id)
        return None
    scope.leases[project_id] = lease
    return lease


def key_for(project_id: str) -> bytearray:
    lease = _find(project_id)
    if lease is None:
        raise ProjectLocked(project_id)
    return lease.key


def has_key(project_id: str) -> bool:
    return _find(project_id) is not None


def release_all() -> None:
    scope = _scope.get()
    if scope is not None:
        scope.close()
    _scope.set(None)


def _retain(projects: Iterable[str | None]) -> dict[str, Lease]:
    mine: dict[str, Lease] = {}
    for project_id in projects:
        if project_id is not None and project_id not in mine:
            lease = _find(project_id)
            if lease is not None:
                mine[project_id] = lease.retain()
    return mine


def _wrap[T](
    coro: Coroutine[Any, Any, T], mine: dict[str, Lease]
) -> tuple[Coroutine[Any, Any, T], Callable[[], None]]:
    released = False

    def release() -> None:
        nonlocal released
        if not released:
            released = True
            for lease in mine.values():
                lease.release()

    async def run() -> T:
        _scope.set(Scope(leases=dict(mine)))
        try:
            return await coro
        finally:
            release()
            _scope.set(None)

    return run(), release


def spawn[T](coro: Coroutine[Any, Any, T], projects: Iterable[str | None] = ()) -> asyncio.Task[T]:
    """``asyncio.create_task`` keeping the caller's keys for ``projects`` (and
    no others) to the task's end, however it ends. The references are taken
    now, in the caller, so the request ending first cannot zero K under the
    task; the task cannot lease anything new."""
    wrapped, release = _wrap(coro, _retain(projects))
    task = asyncio.create_task(wrapped)

    def done(_task: asyncio.Task[T]) -> None:
        release()
        coro.close()

    task.add_done_callback(done)
    return task


def still_unlocked(project_id: str) -> Callable[[], bool]:
    """Whether this request's browser still has the project unlocked, asked
    later (a stream that outlives a Lock)."""
    scope = _scope.get()
    uid = scope.uid if scope is not None else None
    cookie = scope.cookies.get(project_id) if scope is not None else None
    if uid is None:
        return lambda: False
    return lambda: keyring.alive(project_id, uid, cookie)


# --- chain keys ---------------------------------------------------------------
# K held for one chain of automatic replies after the request that set it off
# has gone. Reachable only through ``chain_key`` (the scheduler) and the scope
# of the delivery it runs: never by ``_find``, so it unlocks no route.

CHAIN_SECONDS = 30 * 60


@dataclass
class ChainKey:
    chain_id: str
    project_id: str
    lease: Lease
    deadline: float
    until: str


_chains: dict[str, ChainKey] = {}


def arm_chain(chain_id: str, project_id: str, *, seconds: float = CHAIN_SECONDS) -> bool:
    """Hold this scope's K for the chain until ``seconds`` from now, re-arming
    resets the deadline. False (nothing held) without a lease here, or when
    the unlock it came from has ended since (a Lock during the turn)."""
    scope = _scope.get()
    lease = scope.leases.get(project_id) if scope is not None else None
    if lease is None or not lease.live or not keyring.session_alive(lease.origin):
        return False
    old = _chains.get(chain_id)
    until = (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="seconds")
    _chains[chain_id] = ChainKey(
        chain_id, project_id, lease.retain(), keyring._clock() + seconds, until
    )
    if old is not None:
        old.lease.release()
    return True


def chain_key(chain_id: str) -> ChainKey | None:
    found = _chains.get(chain_id)
    if found is None or not found.lease.live or keyring._clock() >= found.deadline:
        return None
    return found


def armed(project_id: str | None = None) -> list[ChainKey]:
    return [c for c in _chains.values() if project_id is None or c.project_id == project_id]


def drop_chain(chain_id: str) -> ChainKey | None:
    found = _chains.pop(chain_id, None)
    if found is not None:
        found.lease.release()
    return found


def drop_project_chains(project_id: str) -> list[str]:
    gone = [c.chain_id for c in armed(project_id)]
    for chain_id in gone:
        drop_chain(chain_id)
    return gone


def expired_chains() -> list[ChainKey]:
    """Chain keys past their deadline, dropped."""
    now = keyring._clock()
    late = [c for c in _chains.values() if now >= c.deadline]
    for found in late:
        drop_chain(found.chain_id)
    return late


def next_deadline() -> float | None:
    """Seconds until the earliest chain deadline."""
    if not _chains:
        return None
    return max(0.0, min(c.deadline for c in _chains.values()) - keyring._clock())


def under_chain[T](coro: Coroutine[Any, Any, T], found: ChainKey) -> Coroutine[Any, Any, T]:
    """``coro`` run holding a reference to the chain's K, and no other key."""
    wrapped, release = _wrap(coro, {found.project_id: found.lease.retain()})

    async def run() -> T:
        try:
            return await wrapped
        finally:
            release()

    return run()
