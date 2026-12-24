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
— set at the entry of every terminal path: ``begin_persist`` for the final
answer (or the change limit's kept end) that has begun landing in the DB (a
tool turn's earlier steps are committed as they run and still go with a
cancel), and the failure handlers
before their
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

    {"type": "reasoning", "text": str}      # deltas, merged before buffering
    {"type": "content",   "text": str}
    {"type": "notice", "code": str, "detail": str,
     "step": int}            # informational; step only on a wait before a
                             # tool turn's later request (2 or more);
                             # ``earlier_reply_undone`` adds ``files``
                             # (below): a pre-flight sweep took an
                             # unfinished reply back first
    {"type": "step", "n": int, "limit": int}   # n tool steps committed; the
                                               # next request begins
    {"type": "tool_call", "step": int, "index": int, "call_id": str,
     "name": str, "summary": str}           # the model asked; before it runs
    {"type": "tool_result", "step": int, "call_id": str, "row_id": str,
     "ok": bool, "summary": str,            # stored: row_id names the tool row
     "change": {"file_id": str, "action": str},  # a write that stored a
                             # version: created | written | edited |
                             # appended; never content or a path
     "deferred": True,       # ok false: a read after a write in its step,
                             # to run in the next; never a failure
     "proposal": {...} | None,       # a write kept as a proposal: the tool
                             # row's ``proposal`` (its path, never content);
     "proposal_duplicate": True}     # with proposal null: one proposed
                             # already in the reply
    {"type": "done", "content": str, "reasoning": str | None,
     "finish_reason": str, "prompt_tokens": int | None,
     "turn_id": str, "steps": int,          # a send; steps = tool steps committed
     "notices": [{"code": str, "detail": str}]}
                             # notices only on a kept end (code
                             # changes_limit, proposal_repeated,
                             # step_limit or messages_limit, the last
                             # row's turn_end): content "", no answer row
    {"type": "compacted", "upto_message_id": str, "created_at": str,
     "kept_exchanges": int}  # a compaction; the summary is on the detail
    {"type": "cancelled", "draft": str, "steps": int}
                             # user Cancel; appended after rollback; draft
                             # and steps absent for a compaction
    {"type": "error", "error": str, "status": int | None,
     "code": str | None, "detail": str,
     "draft": str, "steps": int}   # draft optional; absent on internal
                             # failures and for a compaction (nothing to
                             # roll back); a send's carries steps, and
                             # ``limit`` for ``step_limit``;
                             # ``pictures_exhausted`` ("byte_room" |
                             # "reply_limit") on a picture-worded
                             # ``loop_guard``/``step_limit``, and
                             # ``pictures_viewed: true`` on an
                             # ``out_of_room`` after pictures

A tool turn's early ends are ``error`` terminals — ``step_limit``,
``loop_guard``, ``out_of_room``, ``tool_call_cut_off``,
``project_mode_off`` (status 403) and ``upstream_failed`` (an error frame
mid-stream) — each removing the whole turn. The kept ends are a ``done``
with no answer, the notice's code saying which: ``changes_limit`` (a write
after the reply's file changes were used up), ``proposal_repeated`` (the
same proposed change again), ``step_limit`` (the step limit in a reply
that proposed) and ``messages_limit`` (a send after the message limit was
reached).
``tool_call`` and ``tool_result`` carry a summary line, never arguments or
results: everything here is buffered for replay.

A send's ``cancelled`` and ``error`` that returned the draft also carry
``dropped_attachments: [{id, filename, why}]`` when the rollback dropped
attachments whose file or version was deleted meanwhile
(``turns.return_to_draft``), and what taking the turn back did to the files
it changed: ``files`` (``filestore.RevertReport.out()``: ``undone``,
``to_later``, ``removed``, ``kept``, ``lost`` and ``dropped``, all six
present) — or ``files_pending: true`` when it couldn't be taken back: the
turn stays, with its file changes, for Undo or the next sweep, and the
draft is not the composer's.

A send's or a compaction's pre-flight sweep that took an earlier reply back
is said once: as the ``earlier_reply_undone`` notice when the stream gets
that far, or else as ``notices: [that notice]`` on the terminal that comes
first (``cancelled``, ``conversation_changed`` or another error before it).

Exactly one "done"/"compacted"/"error"/"cancelled" ends a well-formed
generation, appended AFTER persistence/rollback has committed — subscribers
treat it as "the DB now holds the outcome". ``finish()`` is the
transport-level terminator the hub guarantees even when the task crashes.

Each generation has an ``id`` and an ``origin``: ``user`` for a send or
compaction a person started, ``auto`` for a turn the app started to answer
another chat. A cancel records its reason on the generation before the task
is cancelled (``cancel_reason``: ``stop``, ``preempted``, ``project_stop``,
``drain``, ``delete``, ``request_withdrawn``, ``mode_off``), and may name
the generation it means: a cancel naming another than the one running is
``Stale``, so a Stop or a cross-chat cancel never reaches a generation that
started after it looked. Pre-flights carry their origin too: a person's
send or Compact registers with ``begin_user_preflight``, which in the same
synchronous step stops every automatic pre-flight of the chat (reason
``preempted``), and ``start`` refuses an automatic generation while a
person's pre-flight is open (``UserFirst``). An automatic generation that
has not begun inserting its start row (``begin_insert``) gives way to a
person's send (``preempt``); after that only a Stop ends it.

Listeners (``listen``) are synchronous callbacks: ``on_start`` from
``start``; ``on_idle`` from both points a generation leaves the registry
(its task's end, and a task cancelled before its first step); and
``on_first_event`` when the task marks its response open
(``Generation.mark_first_event``). A listener that raises is logged and
skipped; it never breaks the hub.

Single-process only, by design: the registry lives in app memory, matching
the one-container deployment. Multi-worker uvicorn would need shared state —
out of scope.
"""

import asyncio
import contextlib
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Coroutine
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from bungalow import keyring
from bungalow.log import logger

# Bound on how long wind_down/drain wait for a cancelled (or settling) task:
# long enough for a rollback or persist commit, short enough that a wedged
# task cannot hold a delete or shutdown hostage. Bounds only the WAIT — the
# task itself is not killed at the deadline.
WIND_DOWN_TIMEOUT_S = 5.0
# How long a person's send waits for an automatic reply it pre-empts to wind
# down (it has written nothing, so its rollback is quick) before refusing.
PREEMPT_TIMEOUT_S = WIND_DOWN_TIMEOUT_S

USER = "user"
AUTO = "auto"
ORIGINS = frozenset({USER, AUTO})
CANCEL_REASONS = frozenset(
    {
        "stop",
        "preempted",
        "project_stop",
        "drain",
        "delete",
        "request_withdrawn",
        "mode_off",
        "key",
    }
)
# An automatic generation reaped before its first step (nothing written):
# its terminal's ``outcome`` by cancel reason; any other puts it back.
_REAPED = {
    "stop": "gave_up",
    "project_stop": "gave_up",
    "drain": "paused",
    "mode_off": "paused",
    "key": "paused",
}

Listener = Callable[["Generation"], None]


class AlreadyGenerating(Exception):
    """One generation in flight per conversation."""

    def __init__(self, conversation_id: str) -> None:
        super().__init__(f"conversation {conversation_id} is already generating")
        self.conversation_id = conversation_id


class UserFirst(AlreadyGenerating):
    """An automatic generation refused: a person's send or Compact is in its
    pre-flight for this conversation."""


class Stale(Exception):
    """A cancel named a generation other than the one running."""

    def __init__(self, conversation_id: str, generation_id: str) -> None:
        super().__init__(f"conversation {conversation_id} runs another generation")
        self.conversation_id = conversation_id
        self.generation_id = generation_id


class Preflight(asyncio.Event):
    """A send's, a compaction's or an automatic turn's pre-flight: set when
    it is stopped, with the first ``reason`` given (``stop`` for a person's
    Stop, ``preempted`` when a person's send stops an automatic one).
    ``send_id``: the id a person's client gave its send or Compact, which a
    Stop may name (None when it gave none)."""

    def __init__(self, *, automatic: bool = False, send_id: str | None = None) -> None:
        super().__init__()
        self.automatic = automatic
        self.send_id = send_id
        self.reason: str | None = None

    def stop(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason
        self.set()


class Generation:
    """One in-flight generation: an append-only event buffer plus a done flag.

    Public state: ``conversation_id``, ``kind`` ("send" | "compaction", M4 —
    fixed at ``StreamHub.start``), ``started`` (``time.monotonic()`` at
    creation), ``started_at`` (wall-clock UTC — the API's server-anchored
    ``generating_since``), ``events`` (the buffered event dicts, append-only),
    ``done``, ``cancelled`` (a hub cancel is in flight; set only by
    ``StreamHub.cancel``), ``settling`` (an outcome is being produced; set by
    ``settle``/``begin_persist``), ``persisting`` (set only by
    ``begin_persist``), ``turn_id`` (a send's turn once its user row has
    committed, None before and for a compaction — set by the send task, read
    by the detail to leave the running turn's rows to the stream). Mutate
    only through ``append``/``finish``/``settle``/``begin_persist`` (and
    ``turn_id`` by its task); read freely (single event loop). ``append``
    after ``finish`` raises RuntimeError — the terminal event must be the
    last thing subscribers can see. ``finish`` is idempotent.

    Also fixed at ``start``: ``id`` (hex, what a cancel may name),
    ``origin`` (``user`` | ``auto``), ``uid``, ``project_id`` and
    ``endpoint_id`` (None when the starter did not say), ``holder``
    (an automatic turn's description of what it answers, read by the
    detail and the activity feed; None for a person's) and ``send_id``
    (the id a person's client gave the send or Compact, which its Stop and
    the feed's ``turn_started`` carry; None when none). Set on the way:
    ``cancel_reason`` (by ``StreamHub.cancel``), ``first_event``
    (``mark_first_event``: the response is open) and ``inserting``
    (``begin_insert``: the start row's insert has begun, so a person's
    send no longer pre-empts it).
    """

    def __init__(
        self,
        conversation_id: str,
        *,
        kind: str = "send",
        origin: str = USER,
        uid: str | None = None,
        project_id: str | None = None,
        endpoint_id: str | None = None,
        holder: dict[str, Any] | None = None,
        send_id: str | None = None,
    ) -> None:
        if origin not in ORIGINS:
            raise ValueError(f"unknown origin {origin!r}")
        self.id = uuid4().hex
        self.send_id = send_id
        self.conversation_id = conversation_id
        self.kind = kind
        self.origin = origin
        self.uid = uid
        self.project_id = project_id
        self.endpoint_id = endpoint_id
        self.holder = holder
        self.cancel_reason: str | None = None
        self.first_event: bool = False
        self.inserting: bool = False
        self._hub: StreamHub | None = None
        self.started: float = time.monotonic()
        self.started_at: datetime = datetime.now(UTC)
        self.events: list[dict[str, Any]] = []
        self.done: bool = False
        self.cancelled: bool = False
        self.settling: bool = False
        self.persisting: bool = False
        self.turn_id: str | None = None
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

    def begin_insert(self) -> None:
        """Called by an automatic turn just before its start row's INSERT:
        from here a person's send never pre-empts it (``preemptible``); only
        a Stop, a delete, the drain and the other cancels end it."""
        self.inserting = True

    @property
    def preemptible(self) -> bool:
        """An automatic generation that has written nothing: it gives way
        to a person's send."""
        return self.origin == AUTO and not self.inserting and not self.done

    def mark_first_event(self) -> None:
        """The response is open (the task's first upstream event). Once;
        fires the hub's ``on_first_event`` listeners."""
        if self.first_event:
            return
        self.first_event = True
        if self._hub is not None:
            self._hub._fire("first_event", self)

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

    async def subscribe(self, start: int = 0) -> AsyncIterator[dict[str, Any]]:
        """Async-iterate every event from index ``start``: buffered ones first
        (late/reattaching subscribers replay from the start, or resume after
        what they already applied), then live until ``finish``. Ends after the
        last buffered event once done — subscribing to a finished generation
        yields the rest of its history and returns. Cancelling a subscriber
        never affects the generation."""
        index = start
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


# How many sends of one chat, and of how many chats, are remembered.
SENDS_PER_CHAT = 32
SEND_CHATS = 1000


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
        self._sends: OrderedDict[str, OrderedDict[str, str]] = OrderedDict()
        # Sends, compactions and automatic turns still in their pre-flight
        # (claim, probe, fit check) — before ``start``, so a cancel has no
        # generation to reach. A cancel sets their events; each checks its
        # own right before registering and answers cancelled instead of
        # starting.
        self._preflights: dict[str, set[Preflight]] = {}
        self._listeners: dict[str, list[Listener]] = {
            "start": [],
            "idle": [],
            "first_event": [],
        }

    def listen(
        self,
        *,
        on_start: Listener | None = None,
        on_idle: Listener | None = None,
        on_first_event: Listener | None = None,
    ) -> Callable[[], None]:
        """Register synchronous callbacks (see the module docstring); the
        returned function removes them again."""
        added = [
            (name, callback)
            for name, callback in (
                ("start", on_start),
                ("idle", on_idle),
                ("first_event", on_first_event),
            )
            if callback is not None
        ]
        for name, callback in added:
            self._listeners[name].append(callback)

        def unlisten() -> None:
            for name, callback in added:
                with contextlib.suppress(ValueError):
                    self._listeners[name].remove(callback)

        return unlisten

    def _fire(self, name: str, generation: Generation) -> None:
        for callback in list(self._listeners[name]):
            try:
                callback(generation)
            except Exception as exc:  # noqa: BLE001 — a listener never breaks the hub
                logger.error(
                    "hub %s listener failed for conversation %s: %s",
                    name,
                    generation.conversation_id,
                    type(exc).__name__,
                )

    # --- what became of each send ------------------------------------------

    def send_state(self, conversation_id: str, send_id: str | None) -> str | None:
        """What became of the send or Compact a client named ``send_id``:
        ``running`` (its pre-flight included), ``landed``, or ``back`` (refused,
        stopped or failed: nothing of it is in the chat). None when this
        process never saw it, or saw it too long ago."""
        if send_id is None:
            return None
        return self._sends.get(conversation_id, {}).get(send_id)

    def _note_send(self, conversation_id: str, send_id: str | None, state: str) -> None:
        if send_id is None:
            return
        sends = self._sends.setdefault(conversation_id, OrderedDict())
        sends[send_id] = state
        self._sends.move_to_end(conversation_id)
        while len(sends) > SENDS_PER_CHAT:
            sends.popitem(last=False)
        while len(self._sends) > SEND_CHATS:
            self._sends.popitem(last=False)

    def _note_end(self, generation: Generation) -> None:
        last = generation.events[-1] if generation.events else {}
        landed = last.get("type") in ("done", "compacted") or bool(last.get("files_pending"))
        self._note_send(
            generation.conversation_id, generation.send_id, "landed" if landed else "back"
        )

    def begin_preflight(
        self, conversation_id: str, *, automatic: bool = False, send_id: str | None = None
    ) -> Preflight:
        stop = Preflight(automatic=automatic, send_id=send_id)
        self._preflights.setdefault(conversation_id, set()).add(stop)
        self._note_send(conversation_id, send_id, "running")
        return stop

    def begin_user_preflight(
        self, conversation_id: str, *, send_id: str | None = None
    ) -> Preflight:
        """A person's send or Compact: registered, and every automatic
        pre-flight of the chat stopped (``preempted``), in one synchronous
        step — call it with the in-flight check, before any await, so no
        automatic turn can start in between."""
        stop = self.begin_preflight(conversation_id, send_id=send_id)
        self.stop_preflights(conversation_id, automatic_only=True, reason="preempted")
        return stop

    def end_preflight(self, conversation_id: str, stop: Preflight) -> None:
        waiting = self._preflights.get(conversation_id)
        if waiting is not None:
            if stop in waiting:
                # ``start``, which follows in the same step, says otherwise.
                self._note_send(conversation_id, stop.send_id, "back")
            waiting.discard(stop)
            if not waiting:
                del self._preflights[conversation_id]

    def stop_preflights(
        self,
        conversation_id: str,
        *,
        automatic_only: bool = False,
        reason: str = "stop",
        send_id: str | None = None,
    ) -> bool:
        """Mark every pre-flight for this conversation stopped (only the
        automatic ones with ``automatic_only``; only the one a person's
        client gave ``send_id`` with it), each keeping the first reason it
        was given; False when there is none."""
        waiting = [
            stop
            for stop in self._preflights.get(conversation_id, set())
            if (stop.automatic or not automatic_only)
            and (send_id is None or stop.send_id == send_id)
        ]
        for stop in waiting:
            stop.stop(reason)
        return bool(waiting)

    def user_preflight(self, conversation_id: str) -> bool:
        """Whether a person's send or Compact is in its pre-flight here."""
        return any(not stop.automatic for stop in self._preflights.get(conversation_id, ()))

    def user_preflights(self, conversation_id: str) -> int:
        """How many of a person's sends and Compacts are in their pre-flight
        here (two devices may each have one)."""
        return sum(1 for stop in self._preflights.get(conversation_id, ()) if not stop.automatic)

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
        origin: str = USER,
        uid: str | None = None,
        project_id: str | None = None,
        endpoint_id: str | None = None,
        holder: dict[str, Any] | None = None,
        send_id: str | None = None,
    ) -> Generation:
        """Register a new generation and run ``coro_factory(generation)`` as a
        detached task — persistence must not depend on any HTTP client staying
        connected, so the caller never awaits it; it subscribes instead.
        ``kind`` labels it for the detail's ``generating_kind``; a
        compaction takes the slot exactly as a send does. ``origin``,
        ``uid``, ``project_id``, ``endpoint_id``, ``holder`` and ``send_id`` are fixed on
        the generation (the activity feed routes its events by ``uid``).

        Raises ``AlreadyGenerating`` while one is active for this
        conversation, and ``UserFirst`` for an automatic one while a
        person's pre-flight is open here (``user_preflight``); ``on_start``
        fires once it is registered. The hub calls ``finish()`` when the
        coroutine ends, however it ends; a coroutine crash (anything the
        coroutine's own error handling missed) appends a generic internal
        "error" event so subscribers are never left with a silent
        ``done``.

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
        if origin == AUTO and self.user_preflight(conversation_id):
            raise UserFirst(conversation_id)
        generation = Generation(
            conversation_id,
            kind=kind,
            origin=origin,
            uid=uid,
            project_id=project_id,
            endpoint_id=endpoint_id,
            holder=holder,
            send_id=send_id,
        )
        generation._hub = self
        self._note_send(conversation_id, send_id, "running")
        self._active[conversation_id] = generation
        coro = coro_factory(generation)
        task = keyring.spawn(self._run(generation, coro), [project_id])
        generation._task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(lambda _task: self._reap_unstarted(generation, coro))
        self._fire("start", generation)
        return generation

    def _reap_unstarted(self, generation: Generation, coro: Coroutine[Any, Any, None]) -> None:
        """A task cancelled before its first step never enters ``_run``, so
        its ``finally`` never deregisters it — the conversation would read as
        generating until a restart. Nothing ran, so nothing was written; the
        terminal is a plain ``cancelled`` and the client keeps its own text."""
        if generation.done or self._active.get(generation.conversation_id) is not generation:
            return
        coro.close()
        self._note_end(generation)
        del self._active[generation.conversation_id]
        self._fire("idle", generation)
        terminal: dict[str, Any] = {"type": "cancelled"}
        if generation.origin == AUTO:
            # What becomes of its mail, as an automatic turn's cancels say
            # (the scheduler gives up a Stopped one's question).
            reason = generation.cancel_reason
            terminal |= {
                "outcome": _REAPED.get(reason or "", "requeued"),
                "reason": reason,
                "steps": 0,
            }

        async def settle() -> None:
            await generation.append(terminal)
            await generation.finish()

        finisher = asyncio.ensure_future(settle())
        self._tasks.add(finisher)
        finisher.add_done_callback(self._tasks.discard)

    def get(self, conversation_id: str) -> Generation | None:
        """The active generation for this conversation, or None. A returned
        generation may have just turned ``done`` — callers check the flag."""
        return self._active.get(conversation_id)

    def generating(self, conversation_id: str) -> bool:
        """Whether a generation that isn't done holds this conversation now,
        pre-flights aside."""
        generation = self._active.get(conversation_id)
        return generation is not None and not generation.done

    def busy(self, conversation_id: str) -> bool:
        """Whether a generation that isn't done, or a pre-flight of either
        origin, holds this conversation now — what the admin's cleanup
        leaves alone."""
        generation = self._active.get(conversation_id)
        if generation is not None and not generation.done:
            return True
        return bool(self._preflights.get(conversation_id))

    def generations(self) -> list[Generation]:
        """Every generation registered and not done, in start order."""
        return [g for g in self._active.values() if not g.done]

    def user_pending_on(self, endpoint_id: str) -> bool:
        """Whether a person's generation on this endpoint is still waiting
        for its response to open (no first event yet). A compaction, whose
        reply comes whole, counts until it ends."""
        return any(
            g.origin == USER and g.endpoint_id == endpoint_id and not g.first_event
            for g in self.generations()
        )

    def cancel(
        self,
        conversation_id: str,
        *,
        reason: str = "stop",
        generation_id: str | None = None,
    ) -> bool:
        """Cancel the in-flight generation. True only when THIS call initiated
        a cancellation; False when there is nothing to do — no active
        generation, already done, an outcome already settling (``settle``:
        persistence begun is the no-op-by-contract case, an error rollback in
        progress must not be interrupted), or a previous cancel already in
        flight. With ``generation_id``, raises ``Stale`` when a different
        generation holds the conversation: a cancel names the one it means.

        Sets ``generation.cancel_reason`` and ``generation.cancelled``
        BEFORE cancelling the task, so the coroutine's CancelledError
        handler can tell a hub cancel from a task cancelled around the hub,
        and why. The hub appends no events for a cancel — the coroutine
        owns the "cancelled" event and the rollback.
        """
        if reason not in CANCEL_REASONS:
            raise ValueError(f"unknown cancel reason {reason!r}")
        generation = self._active.get(conversation_id)
        if generation is None or generation.done:
            return False
        if generation_id is not None and generation.id != generation_id:
            raise Stale(conversation_id, generation_id)
        if generation.settling or generation.cancelled:
            return False
        assert generation._task is not None  # set in start(), same sync block
        generation.cancel_reason = reason
        generation.cancelled = True
        generation._task.cancel()
        return True

    async def preempt(self, conversation_id: str, *, timeout: float | None = None) -> bool:
        """A person's send or Compact finding the conversation held: an
        automatic generation that has written nothing (``preemptible``) is
        cancelled (``preempted``) and waited for, bounded by ``timeout``
        (``PREEMPT_TIMEOUT_S`` by default). True when nothing holds the
        conversation now; False when something still does — a person's
        generation, an automatic one past ``begin_insert``, or one still
        winding down at the bound (the route then refuses; it never
        proceeds over a live turn)."""
        generation = self._active.get(conversation_id)
        if generation is None or generation.done:
            return True
        if not generation.preemptible:
            return False
        self.cancel(conversation_id, reason="preempted", generation_id=generation.id)
        task = generation._task
        bound = PREEMPT_TIMEOUT_S if timeout is None else timeout
        if task is not None and not task.done():
            done, _ = await asyncio.wait({task}, timeout=bound)
            if not done:
                logger.warning(
                    "automatic generation for conversation %s still winding down after %.1fs",
                    conversation_id,
                    bound,
                )
                return False
        return not self.generating(conversation_id)

    async def wind_down(
        self,
        conversation_id: str,
        *,
        reason: str = "delete",
        timeout: float = WIND_DOWN_TIMEOUT_S,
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
        self.cancel(conversation_id, reason=reason)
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
            # False = settling: still waited on.
            self.cancel(generation.conversation_id, reason="drain")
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
                self._note_end(generation)
                del self._active[generation.conversation_id]
                self._fire("idle", generation)
            finisher = asyncio.ensure_future(generation.finish())
            self._tasks.add(finisher)
            finisher.add_done_callback(self._tasks.discard)
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(finisher)


# App wiring (routes implementer): one hub per process. Attach to app.state in
# create_app or import directly; tests build their own StreamHub instances.
hub = StreamHub()
