"""The app-wide decode and render gates, shared by the attachment upload and
the project file store so the memory envelope (``limits.fixed_envelope``)
still counts two decodes and two renders whoever asks; the file tools'
pool; the one-task-per-key registry previews and attachment copies render
through; and the bounded body reader both upload routes stream through."""

import asyncio
import contextvars
import functools
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable
from concurrent.futures import Executor, ThreadPoolExecutor
from typing import Any

from fastapi import FastAPI, Request
from starlette.datastructures import State

from bungalow import keyring, pdf

# How many Pillow DECODES may run at once. Each can peak at a few hundred MB
# under ``attachments.MAX_IMAGE_PIXELS`` (compose.yml's memory limit is sized
# to this count), and asyncio's default executor would otherwise run
# min(32, ncpu + 4) of them — one user looping curl on a near-cap image could
# take the host's memory, not just the app's. A dedicated pool rather than a
# Semaphore: it bounds by construction and binds to no event loop. Only
# decodes (and the store's header reads, which Pillow may make whole) go
# through it: classification and file writes run on the default pool, so a
# text upload never queues behind other users' decodes, and ``decode_gate``
# admits one decode per user, so one user's burst holds at most one of the
# two workers.
TRANSCODE_CONCURRENCY = 2
TRANSCODE_POOL = ThreadPoolExecutor(
    max_workers=TRANSCODE_CONCURRENCY, thread_name_prefix="transcode"
)
# The file tools' reads and searches, app-wide: each holds a 64 KiB chunk and
# a window of at most one result, and stops at its own deadline (counted
# from when a worker picks it up) or its cancel flag.
TOOL_CONCURRENCY = 2
TOOL_POOL = ThreadPoolExecutor(max_workers=TOOL_CONCURRENCY, thread_name_prefix="tools")


def decode_gate(app: FastAPI, uid: str) -> asyncio.Semaphore:
    """At most one decode in flight per user: a ``Semaphore(1)`` per uid on
    ``app.state.decode_gates``, created lazily under the app's running loop
    (a Semaphore binds to the loop it is first contended on, so a module-
    level registry would go stale across the per-test loops). The registry
    grows with the distinct uids seen since startup — proxy-asserted, not
    attacker-chosen — and is not pruned."""
    gates: dict[str, asyncio.Semaphore] = app.state.decode_gates
    gate = gates.get(uid)
    if gate is None:
        gate = gates[uid] = asyncio.Semaphore(1)
    return gate


def render_gate(app: FastAPI) -> asyncio.Semaphore:
    """``pdf.RENDER_CONCURRENCY`` renders in flight app-wide, lazily created
    under the running loop like the decode gates."""
    gate = getattr(app.state, "render_gate", None)
    if gate is None:
        gate = app.state.render_gate = asyncio.Semaphore(pdf.RENDER_CONCURRENCY)
    return gate


async def in_pool(pool: Executor, fn: Callable[..., Any], *args: Any) -> Any:
    """``fn(*args)`` on ``pool`` in a copy of the caller's context, so the
    request's project keys reach the thread (``run_in_executor`` alone drops them)."""
    context = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(pool, context.run, fn, *args)


async def shared(
    state: State,
    key: tuple[Any, ...],
    make: Callable[[], Coroutine[Any, Any, Any]],
    *,
    projects: Iterable[str | None] = (),
) -> Any:
    """One task per ``key`` on ``state.renditions``: the first caller starts
    ``make()``, every caller awaits it shielded, so one that leaves never
    kills work another waits on (and shutdown cancels the registry). Keys
    carry the blob id at index 1. The task keeps the starter's keys for
    ``projects`` to its end (``keyring.spawn``)."""
    renditions: dict[tuple[Any, ...], asyncio.Task[Any]] = state.renditions
    task = renditions.get(key)
    if task is None:
        task = keyring.spawn(make(), projects)
        renditions[key] = task
        task.add_done_callback(functools.partial(_shared_done, renditions, key))
    return await asyncio.shield(task)


def _shared_done(
    renditions: dict[tuple[Any, ...], asyncio.Task[Any]],
    key: tuple[Any, ...],
    task: asyncio.Task[Any],
) -> None:
    if renditions.get(key) is task:
        del renditions[key]
    if not task.cancelled():
        task.exception()  # retrieved: every caller may have left


class BodyStalled(Exception):
    """No chunk arrived within the idle bound."""


class BodyOverLimit(Exception):
    """More bytes arrived than the caller's limit."""


# How long a body may arrive below its floor before the floor counts.
FLOOR_GRACE_S = 60.0


async def bounded_stream(
    request: Request, limit: int, idle_s: float, *, floor_bps: int = 0
) -> AsyncIterator[bytes]:
    """The request body's non-empty chunks, counted as they arrive: past
    ``limit`` bytes raises ``BodyOverLimit`` (Content-Length is never trusted
    to accept), and a wait of more than ``idle_s`` for one chunk raises
    ``BodyStalled``; so does, past ``FLOOR_GRACE_S``, an average below
    ``floor_bps`` bytes a second (a byte now and then would hold the caller's
    place for good). ``ClientDisconnect`` passes through."""
    total = 0
    since = time.monotonic() + FLOOR_GRACE_S
    chunks = request.stream().__aiter__()
    while True:
        try:
            chunk = await asyncio.wait_for(chunks.__anext__(), idle_s)
        except StopAsyncIteration:
            return
        except TimeoutError:
            raise BodyStalled from None
        if not chunk:
            continue
        total += len(chunk)
        if total > limit:
            raise BodyOverLimit
        if total < floor_bps * (time.monotonic() - since):
            raise BodyStalled
        yield chunk
