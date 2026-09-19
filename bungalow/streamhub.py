"""In-process registry of active generations.

A send starts ONE detached generation task per conversation. The task owns the
whole outcome (upstream call, persistence, rollback-to-draft) and appends
events to its ``Generation``; the hub owns liveness. HTTP clients are pure
subscribers: any number may attach (same or another device — that is the
cross-device reattach), each replaying the buffered events then following
live, and none of them keeps the generation alive. A closed tab must not lose
a response.

Cancellation is hub-level: ``StreamHub.cancel`` aborts the detached task
UNLESS the coroutine has started settling an outcome (``Generation.settle``
— set at the entry of every terminal path: ``begin_persist`` for a response
that has begun landing in the DB, and the failure handlers before their
rollback, so a cancel can never interrupt a rollback-in-progress and strand
the conversation without a terminal event). The hub only delivers the
CancelledError; the coroutine's own handler must emit the "cancelled" event
and roll back, and must distinguish a hub cancel from a task cancelled
around the hub via ``Generation.cancelled`` — set by ``cancel()`` BEFORE the
task is cancelled, so a bare CancelledError with the flag unset means the
hub was bypassed (loop teardown, not any deliberate path): re-raise, touch
nothing.

The owner-is-gone paths exist because ``cancel`` alone has one call site,
behind the conversation row: ``wind_down(conversation_id)`` for a
conversation delete and ``drain()`` for process shutdown. Both cancel
through ``cancel()`` — so the coroutine's rollback-to-draft still runs and
subscribers still get a terminal event — then wait, bounded, for the tasks
to finish; an outcome already settling is waited out rather than cancelled.

There are two KINDS of generation: a send, and a compaction (``POST
…/compact``), which takes the same per-conversation slot — one in flight,
``generating`` on every device, the same cancel route — but emits no deltas
and ends with its own terminal. ``Generation.kind`` ("send" | "compaction")
tells the detail which one is running; the hub treats both alike.

Event vocabulary (produced by the routes layer, relayed verbatim; the hub is
transport, not policy)::

    {"type": "reasoning", "text": str}
    {"type": "content",   "text": str}
    {"type": "notice", "code": str, "detail": str}   # informational, pre-delta
    {"type": "done", "content": str, "reasoning": str | None,
     "finish_reason": str, "prompt_tokens": int | None}   # a send
    {"type": "compacted", "upto_message_id": str, "created_at": str,
     "kept_exchanges": int}  # a compaction; the summary is on the detail
    {"type": "cancelled", "draft": str}  # user Cancel; appended after rollback;
                                         # draft absent for a compaction
    {"type": "error", "error": str, "status": int | None,
     "code": str | None, "detail": str,
     "draft": str}           # draft optional; absent on internal failures
                             # and for a compaction (nothing to roll back)

Exactly one "done"/"compacted"/"error"/"cancelled" ends a well-formed
generation, appended AFTER persistence/rollback has committed — subscribers
treat it as "the DB now holds the outcome". ``finish()`` is the
transport-level terminator the hub guarantees even when the task crashes.

Single-process only, by design: the registry lives in app memory, matching
the one-container deployment. Multi-worker uvicorn would need shared state —
out of scope.
"""

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from datetime import UTC, datetime
from typing import Any

from bungalow.log import logger

# Bound on how long wind_down/drain wait for a cancelled (or settling) task:
# long enough for a rollback or persist commit, short enough that a wedged
# task cannot hold a delete or shutdown hostage. Bounds only the WAIT — the
# task itself is not killed at the deadline.
WIND_DOWN_TIMEOUT_S = 5.0


class AlreadyGenerating(Exception):
    """One generation in flight per conversation."""

    def __init__(self, conversation_id: str) -> None:
        super().__init__(f"conversation {conversation_id} is already generating")
        self.conversation_id = conversation_id


class Generation:
    """One in-flight generation: an append-only event buffer plus a done flag.

    Public state: ``conversation_id``, ``kind`` ("send" | "compaction", M4 —
    fixed at ``StreamHub.start``), ``started`` (``time.monotonic()`` at
    creation), ``started_at`` (wall-clock UTC — the API's server-anchored
    ``generating_since``), ``events`` (the buffered event dicts, append-only),
    ``done``, ``cancelled`` (a hub cancel is in flight; set only by
    ``StreamHub.cancel``), ``settling`` (an outcome is being produced; set by
    ``settle``/``begin_persist``), ``persisting`` (set only by
    ``begin_persist``). Mutate only through
    ``append``/``finish``/``settle``/``begin_persist``; read freely (single
    event loop). ``append`` after ``finish`` raises RuntimeError — the
    terminal event must be the last thing subscribers can see. ``finish`` is
    idempotent.
    """

    def __init__(self, conversation_id: str, *, kind: str = "send") -> None:
        self.conversation_id = conversation_id
        self.kind = kind
        self.started: float = time.monotonic()
        self.started_at: datetime = datetime.now(UTC)
        self.events: list[dict[str, Any]] = []
        self.done: bool = False
        self.cancelled: bool = False
        self.settling: bool = False
        self.persisting: bool = False
        self._cond = asyncio.Condition()
        self._task: asyncio.Task[None] | None = None  # set by StreamHub.start

    def settle(self) -> None:
        """The outcome-settlement barrier: the coroutine calls this at the
        ENTRY of every terminal path — before its first persistence write
        (via ``begin_persist``) and as the first statement of each failure
        handler, before the rollback's awaits. From here on
        ``StreamHub.cancel`` is a no-op: a cancel delivered mid-rollback would
        escape the handler (CancelledError is not an Exception) and end the
        stream with no terminal event at all. Sound on one event loop: both
        this and ``cancel()`` are synchronous, so they interleave only at
        await points — a cancel that finds ``settling`` unset lands its
        CancelledError at the coroutine's CURRENT suspension point, which is
        still pre-barrier."""
        self.settling = True

    def begin_persist(self) -> None:
        """The persistence barrier, a settled outcome by definition: called
        immediately before the first persistence write — a response that has
        begun landing in the DB is never torn back out."""
        self.settle()
        self.persisting = True

    async def append(self, event: dict[str, Any]) -> None:
        """Buffer ``event`` and wake every subscriber."""
        async with self._cond:
            if self.done:
                raise RuntimeError("append after finish")
            self.events.append(event)
            self._cond.notify_all()

    async def finish(self) -> None:
        """Mark the generation over and release subscribers. Idempotent."""
        async with self._cond:
            self.done = True
            self._cond.notify_all()

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        """Async-iterate every event: buffered ones first (late/reattaching
        subscribers replay from the start), then live until ``finish``. Ends
        after the last buffered event once done — subscribing to a finished
        generation yields the full history and returns. Cancelling a
        subscriber never affects the generation."""
        index = 0
        while True:
            async with self._cond:
                while index >= len(self.events) and not self.done:
                    await self._cond.wait()
                batch = self.events[index:]
                finished = self.done
            index += len(batch)
            for event in batch:
                yield event
            if finished:
                return


class StreamHub:
    """Registry keyed by conversation id. ``start`` enforces the
    one-generation-per-conversation rule; completion (not the HTTP request)
    deregisters, so ``get`` answers "is this conversation generating?"."""

    def __init__(self) -> None:
        self._active: dict[str, Generation] = {}
        # Strong refs: a detached asyncio task with no reference can be GC'd
        # mid-flight.
        self._tasks: set[asyncio.Task[None]] = set()
        # M8.2: per-conversation change counters. Undo bumps one; a send
        # captures it at its pre-flight check and refuses to insert its row
        # if it moved meanwhile — the send's history was assembled against
        # turns Undo has since removed, and its commit would wipe the draft
        # Undo returned. In-process, like the registry.
        self._epochs: dict[str, int] = {}

    def epoch(self, conversation_id: str) -> int:
        return self._epochs.get(conversation_id, 0)

    def bump(self, conversation_id: str) -> int:
        self._epochs[conversation_id] = self.epoch(conversation_id) + 1
        return self._epochs[conversation_id]

    def start(
        self,
        conversation_id: str,
        coro_factory: Callable[[Generation], Coroutine[Any, Any, None]],
        *,
        kind: str = "send",
    ) -> Generation:
        """Register a new generation and run ``coro_factory(generation)`` as a
        detached task — persistence must not depend on any HTTP client staying
        connected, so the caller never awaits it; it subscribes instead.
        ``kind`` labels it for the detail's ``generating_kind``; a
        compaction takes the slot exactly as a send does.

        Raises ``AlreadyGenerating`` while one is active for this
        conversation. The hub calls ``finish()`` when the coroutine ends,
        however it ends; a coroutine crash (anything the coroutine's own
        error handling missed) appends a generic internal "error" event so
        subscribers are never left with a silent ``done``.

        Cancellation contract for the coroutine: its CancelledError handler
        MUST check ``generation.cancelled`` — True is a hub cancel (user
        Cancel, conversation delete, or the shutdown drain: roll back, append
        the "cancelled" event, re-raise); False means the task was cancelled
        around the hub, e.g. loop teardown (re-raise untouched, no events, no
        DB writes).
        """
        existing = self._active.get(conversation_id)
        if existing is not None and not existing.done:
            raise AlreadyGenerating(conversation_id)
        generation = Generation(conversation_id, kind=kind)
        self._active[conversation_id] = generation
        task = asyncio.create_task(self._run(generation, coro_factory(generation)))
        generation._task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return generation

    def get(self, conversation_id: str) -> Generation | None:
        """The active generation for this conversation, or None. A returned
        generation may have just turned ``done`` — callers check the flag."""
        return self._active.get(conversation_id)

    def cancel(self, conversation_id: str) -> bool:
        """Cancel the in-flight generation. True only when THIS call initiated
        a cancellation; False when there is nothing to do — no active
        generation, already done, an outcome already settling (``settle``:
        persistence begun is the no-op-by-contract case, an error rollback in
        progress must not be interrupted), or a previous cancel already in
        flight.

        Sets ``generation.cancelled`` BEFORE cancelling the task, so the
        coroutine's CancelledError handler can tell a hub cancel from a task
        cancelled around the hub. The hub appends no events for a cancel —
        the coroutine owns the "cancelled" event and the rollback.
        """
        generation = self._active.get(conversation_id)
        if generation is None or generation.done or generation.settling or generation.cancelled:
            return False
        assert generation._task is not None  # set in start(), same sync block
        generation.cancelled = True
        generation._task.cancel()
        return True

    async def wind_down(
        self, conversation_id: str, *, timeout: float = WIND_DOWN_TIMEOUT_S
    ) -> bool:
        """The owner-is-gone path for ONE conversation :
        cancel any in-flight generation — through ``cancel()``, so the
        coroutine still rolls back to draft and subscribers still get the
        "cancelled" terminal — then wait, bounded by ``timeout``, for the
        task to finish. An outcome already settling (persist or rollback in
        progress) is not cancelled; the wait lets it land instead.

        Call this BEFORE destroying what the generation writes to: the
        cancelled task's rollback touches the conversation row and its
        messages, so the row must outlive the wind-down.

        True when no task remains within the bound (or none was active);
        False on timeout — callers proceed either way (the bound exists so a
        wedged task cannot make its owner undeletable), losing only the
        writes-before-deletion ordering for that one task.
        """
        generation = self._active.get(conversation_id)
        if generation is None or generation.done:
            return True
        # False here means already settling or already being cancelled —
        # either way the task is finishing on its own: just wait.
        self.cancel(conversation_id)
        task = generation._task
        if task is None or task.done():
            return True
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            logger.warning(
                "generation for conversation %s still winding down after %.1fs",
                conversation_id,
                timeout,
            )
            return False
        return True

    async def drain(self, *, timeout: float = WIND_DOWN_TIMEOUT_S) -> None:
        """The process-shutdown drain: cancel every
        in-flight generation with the SAME rollback-to-draft semantics as a
        user Cancel — ``cancel()`` sets the hub flag, so each coroutine
        returns its user message to ``conversations.draft`` instead of
        stranding an unanswered turn — then wait, bounded in TOTAL by
        ``timeout``, for the tasks to finish. Call before closing shared
        resources the tasks stream through (the upstream HTTP client)."""
        generations = [g for g in self._active.values() if not g.done]
        for generation in generations:
            self.cancel(generation.conversation_id)  # False = settling: still waited on
        tasks = {
            g._task for g in generations if g._task is not None and not g._task.done()
        }
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        if pending:
            logger.warning(
                "%d generation task(s) still winding down at shutdown", len(pending)
            )

    async def _run(self, generation: Generation, coro: Coroutine[Any, Any, None]) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            # Hub cancel: the coroutine's handler owns the outcome ("cancelled"
            # event + rollback) — appending the generic error here would
            # misreport a deliberate cancel as a crash. hub=False means the
            # hub was bypassed (loop teardown): no events, subscribers are
            # dying with the loop.
            logger.info(
                "generation task for conversation %s cancelled (hub=%s)",
                generation.conversation_id,
                generation.cancelled,
            )
            raise
        except BaseException as exc:  # noqa: BLE001 — "however it ends" needs even SystemExit
            # Metadata only: exception text can echo content the coroutine
            # was handling.
            logger.error(
                "generation task for conversation %s died: %s",
                generation.conversation_id,
                type(exc).__name__,
            )
            if not generation.done:
                await generation.append(
                    {
                        "type": "error",
                        "error": "internal",
                        "status": None,
                        "detail": "generation failed",
                    }
                )
        finally:
            # A cancel delivered mid-finally (e.g. while finish() contends the
            # condition lock) must not leak the hub entry or leave subscribers
            # parked forever: deregister synchronously before any await, then
            # shield the notify so it completes even if THIS task is dying.
            # The finisher rides self._tasks so it cannot be GC'd mid-flight.
            if self._active.get(generation.conversation_id) is generation:
                del self._active[generation.conversation_id]
            finisher = asyncio.ensure_future(generation.finish())
            self._tasks.add(finisher)
            finisher.add_done_callback(self._tasks.discard)
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(finisher)


# App wiring (routes implementer): one hub per process. Attach to app.state in
# create_app or import directly; tests build their own StreamHub instances.
hub = StreamHub()
