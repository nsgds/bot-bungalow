import asyncio

import pytest

from bungalow import crypto, keyring
from bungalow.keyring import Keyring, ProjectLocked


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def ring():
    clock = Clock()
    return Keyring(clock), clock


def test_unlock_then_lease(ring):
    r, _ = ring
    key = crypto.new_key()
    cookie = r.unlock("p1", "u1", key)
    lease = r.lease("p1", "u1", cookie)
    assert lease is not None and bytes(lease.key) == key


def test_lease_refuses_other_project_user_or_garbage(ring):
    r, _ = ring
    cookie = r.unlock("p1", "u1", crypto.new_key())
    assert r.lease("p2", "u1", cookie) is None
    assert r.lease("p1", "u2", cookie) is None
    assert r.lease("p1", "u1", None) is None
    assert r.lease("p1", "u1", "garbage") is None


def test_idle_and_absolute_expiry(ring):
    r, clock = ring
    cookie = r.unlock("p1", "u1", crypto.new_key())
    clock.t += keyring.IDLE_SECONDS - 1
    assert r.lease("p1", "u1", cookie) is not None
    for _ in range(6):
        clock.t += keyring.IDLE_SECONDS - 1
        r.lease("p1", "u1", cookie)
    assert r.lease("p1", "u1", cookie) is None
    cookie = r.unlock("p1", "u1", crypto.new_key())
    clock.t += keyring.IDLE_SECONDS + 1
    assert r.lease("p1", "u1", cookie) is None
    assert r.session_count() == 0


def test_expiry_does_not_refresh(ring):
    r, clock = ring
    cookie = r.unlock("p1", "u1", crypto.new_key())
    start = clock.t
    clock.t += 100
    assert r.expiry(cookie, "p1", "u1") == (
        start + keyring.IDLE_SECONDS,
        start + keyring.ABSOLUTE_SECONDS,
    )
    clock.t += keyring.IDLE_SECONDS
    assert r.expiry(cookie, "p1", "u1") is None


def test_caps_evict_oldest(ring):
    r, clock = ring
    cookies = []
    for _ in range(keyring.PER_PROJECT + 1):
        clock.t += 1
        cookies.append(r.unlock("p1", "u1", crypto.new_key()))
    assert r.lease("p1", "u1", cookies[0]) is None
    assert all(r.lease("p1", "u1", c) is not None for c in cookies[1:])
    for i in range(keyring.PER_USER + 1):
        clock.t += 1
        r.unlock(f"q{i}", "u2", crypto.new_key())
    assert sum(1 for s in r._sessions.values() if s.uid == "u2") == keyring.PER_USER


def test_lock_one_or_all(ring):
    r, _ = ring
    a = r.unlock("p1", "u1", crypto.new_key())
    b = r.unlock("p1", "u1", crypto.new_key())
    r.lock("p1", crypto.cookie_sid(a))
    assert r.lease("p1", "u1", a) is None and r.lease("p1", "u1", b) is not None
    r.lock("p1")
    assert r.lease("p1", "u1", b) is None


def test_release_zeroes_key():
    lease = keyring.Lease("p1", bytearray(b"k" * 32))
    lease.retain()
    lease.release()
    assert lease.live and lease.key == bytearray(b"k" * 32)
    lease.release()
    assert not lease.live and lease.key == bytearray(32)
    with pytest.raises(ProjectLocked):
        lease.retain()


async def test_context_hold_and_release():
    keyring.hold(keyring.Lease("p1", bytearray(b"k" * 32)))
    assert keyring.has_key("p1") and bytes(keyring.key_for("p1")) == b"k" * 32
    keyring.release_all()
    with pytest.raises(ProjectLocked):
        keyring.key_for("p1")


async def test_carried_task_outlives_request():
    lease = keyring.Lease("p1", bytearray(b"k" * 32))
    gate = asyncio.Event()

    async def work():
        await gate.wait()
        return bytes(keyring.key_for("p1"))

    async def request():
        keyring.hold(lease)
        task = keyring.spawn(work(), ["p1"])
        keyring.release_all()
        return task

    task = await asyncio.create_task(request())
    gate.set()
    assert await task == b"k" * 32
    assert not lease.live


async def test_uncarried_task_fails_after_release():
    lease = keyring.Lease("p1", bytearray(b"k" * 32))
    gate = asyncio.Event()

    async def work():
        await gate.wait()
        keyring.key_for("p1")

    async def request():
        keyring.hold(lease)
        task = asyncio.create_task(work())
        keyring.release_all()
        return task

    task = await asyncio.create_task(request())
    gate.set()
    with pytest.raises(ProjectLocked):
        await task


async def test_request_scope_leases_on_demand_and_closes():
    r = keyring.keyring
    key = crypto.new_key()
    cookie = r.unlock("pq", "u1", key)
    token = keyring.open_scope()
    keyring.bind("u1", {keyring.COOKIE_PREFIX + "pq": cookie, "other": "x"}, refresh=True)
    scope = keyring.current()
    assert scope.leases == {}
    assert bytes(keyring.key_for("pq")) == key
    lease = scope.leases["pq"]
    gate = asyncio.Event()

    async def stray():
        await gate.wait()
        return keyring.has_key("pq")

    task = asyncio.create_task(stray())
    keyring.close_scope(token)
    assert not lease.live
    gate.set()
    assert await task is False
    r.lock("pq")


async def test_stale_cookie_is_noted():
    token = keyring.open_scope()
    keyring.bind("u1", {keyring.COOKIE_PREFIX + "gone": "AAAA"}, refresh=True)
    assert not keyring.has_key("gone")
    assert keyring.current().stale == {"gone"}
    keyring.close_scope(token)


async def test_background_request_does_not_refresh():
    clock = Clock()
    r = Keyring(clock)
    cookie = r.unlock("p1", "u1", crypto.new_key())
    clock.t += 100
    assert r.lease("p1", "u1", cookie, refresh=False) is not None
    assert r.expiry(cookie, "p1", "u1")[0] == 1000.0 + keyring.IDLE_SECONDS
    r.lease("p1", "u1", cookie)
    assert r.expiry(cookie, "p1", "u1")[0] == 1100.0 + keyring.IDLE_SECONDS


async def test_spawn_leases_named_projects_first():
    key = crypto.new_key()
    cookie = keyring.keyring.unlock("pc", "u1", key)
    token = keyring.open_scope()
    keyring.bind("u1", {keyring.COOKIE_PREFIX + "pc": cookie}, refresh=True)

    async def work():
        return bytes(keyring.key_for("pc"))

    task = keyring.spawn(work(), ["pc", None])
    keyring.close_scope(token)
    assert await task == key
    keyring.keyring.lock("pc")


async def test_spawned_task_cancelled_before_start_releases():
    lease = keyring.Lease("ps", bytearray(b"k" * 32))
    keyring.hold(lease)

    async def work():
        return 1

    task = keyring.spawn(work(), ["ps"])
    keyring.release_all()
    assert lease.live
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not lease.live


async def test_spawned_task_keeps_key_after_request():
    lease = keyring.Lease("ps", bytearray(b"k" * 32))
    keyring.hold(lease)

    async def work():
        await asyncio.sleep(0)
        return bytes(keyring.key_for("ps"))

    task = keyring.spawn(work(), ["ps"])
    keyring.release_all()
    assert await task == b"k" * 32
    assert not lease.live


async def test_spawn_keeps_only_the_named_projects():
    a = keyring.Lease("pa", bytearray(b"a" * 32))
    b = keyring.Lease("pb", bytearray(b"b" * 32))
    keyring.hold(a)
    keyring.hold(b)

    async def work():
        await asyncio.sleep(0)
        assert not keyring.has_key("pb")
        return bytes(keyring.key_for("pa"))

    task = keyring.spawn(work(), ["pa"])
    keyring.release_all()
    assert not b.live
    assert await task == b"a" * 32
    assert not a.live


def test_lease_sweeps_expired_sessions():
    now = [1000.0]
    r = keyring.Keyring(clock=lambda: now[0])
    r.unlock("p1", "u1", crypto.new_key())
    r.unlock("p2", "u1", crypto.new_key())
    assert r.session_count() == 2
    now[0] += keyring.IDLE_SECONDS + 1
    r.lease("p3", "u1", None)
    assert r.session_count() == 0


async def test_sweeper_ends_expired_sessions_unasked(monkeypatch):
    now = [1000.0]
    r = keyring.Keyring(clock=lambda: now[0])
    r.unlock("p1", "u1", crypto.new_key())
    monkeypatch.setattr(keyring, "keyring", r)
    now[0] += keyring.ABSOLUTE_SECONDS + 1
    task = asyncio.create_task(keyring.run_sweeper(interval=0.01))
    await asyncio.sleep(0.05)
    task.cancel()
    assert r.session_count() == 0


def test_still_unlocked_follows_the_session():
    key = crypto.new_key()
    cookie = keyring.keyring.unlock("pu", "u1", key)
    token = keyring.open_scope()
    keyring.bind("u1", {keyring.COOKIE_PREFIX + "pu": cookie}, refresh=True)
    check = keyring.still_unlocked("pu")
    keyring.close_scope(token)
    assert check()
    keyring.keyring.lock("pu")
    assert not check()
