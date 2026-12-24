"""The scheduler of automatic replies between the chats of a project: it
starts an automatic turn (``turnrun``, ``origin`` ``auto``) when a piece of
mail waits that starts one (``mail.ready``) — a request to a chat, which
answers it; an answer or failure notice back to the chat that asked, which
carries on — and nothing stops it.

One per app (``app.state.scheduler``), woken by events rather than polling:
a turn's landing (its mail may start another), a delivery's end (its slot
is free), a turn's end in a chat after the person's grace, a person's
generation opening its response (the endpoint is free), the mail and
automatic routes, the admin's limits and modes, plus a ``SAFETY_TICK_S``
tick. Every pass at least ``SAFETY_TICK_S`` after the last sweep (by the
clock, however often it is woken) also sweeps a chat left holding
delivered mail with no turn to land or take it back — a rollback that
failed, whose pending end the sweep then applies.

What it never does:
- start in a chat where a person has a send or Compact in its pre-flight,
  in the ``USER_FIRST_GRACE_S`` after any turn there ends, or while a
  person's generation on the same endpoint waits for its first event — the
  person's comes first;
- run two automatic turns in one project, or more than the admin's cap
  (``auto_cap``) on the whole server — projects taken in turn across owners
  (round robin), oldest first within one; at 0 nothing starts anywhere and
  what waits is ``held`` (setting 0 stops, charges and pauses nothing
  itself: one running finishes and is charged as usual);
- start a chain's turn once its replies (``budget``) or its shared file
  changes (``changes_allowed``) are used up: the chain pauses instead, for
  the person's go-ahead (``mail.pause_chains``);
- dispatch while Project Mode is off: the first wake that sees it off stops
  every automatic turn and pre-flight and pauses what waits (``mode_off``);
- cancel a delivery on ``stop()``: the running turns are left to the drain.

A delivery takes the chat's pre-flight (automatic) and captures the chat's
epoch in the same synchronous step as the checks above, runs the turn's
pre-flight (``turnrun.plan_turn``) — a refusal becomes what the mail that
dispatched it is (``_refused``) — and starts the turn only if, checked
again synchronously right before ``hub.start``, nothing holds the chat, no
person's pre-flight is open and the cap is not 0 (set meanwhile: it waits,
``held``, nothing claimed). It waits for the turn with
``asyncio.wait``, never awaiting the task itself, and its slot is freed by
its task's done-callback however it ends. A Stop of the delivery's
pre-flight, or of its turn before the turn's first step (the hub reaps it,
nothing written), gives up on its question as a Stop of the turn would.

The queue it keeps is served to the activity feed (``feed.set_queue``) and
to each chat's detail (``waiting``). Nothing is persisted here: a restart
pauses what waits (``main.py``), and nothing resumes on its own.
"""

import asyncio
import contextlib
import functools
import itertools
import time
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from typing import Any

import aiosqlite
from fastapi import FastAPI

from bungalow import codec, keyring, limits, mail, modes, turnrun, turns
from bungalow.db import connect, db_path
from bungalow.feed import feed
from bungalow.log import logger
from bungalow.streamhub import AUTO, USER, AlreadyGenerating, Generation, Preflight, Stale, hub

SAFETY_TICK_S = 30.0
# After any turn ends in a chat, nothing automatic starts there for this
# long: the composer re-enabled by that end can send first.
USER_FIRST_GRACE_S = 3.0
# A delivery refused for a passing reason (a sweep that failed, the piece
# taken meanwhile) is not tried again in that chat for this long.
RETRY_AFTER_S = 10.0
# Why queued automatic work waits (the third wait-line cause): another
# automatic reply runs in its project, the server's cap (1 or more) is
# reached, or the cap is 0 — every automatic reply on hold, whatever runs.
PROJECT, SERVER, HELD = "project", "server", "held"
# Refusals that fail the question as its model failing would: the asker is
# told at once, the question held for a hand answer.
_FAILURES = {
    "model_unavailable": "model_unavailable",
    "images_over_budget": "images_over_budget",
    "context_overflow": "out_of_room",
    "mail_does_not_fit": "out_of_room",
}


# The cancels that give up a question: the person's Stop, of the chat or
# of the whole project.
_GIVE_UP = frozenset({"stop", "project_stop"})

_closing: set[asyncio.Task[None]] = set()


async def _connect(data_dir: Any) -> aiosqlite.Connection:
    """``connect``, except that a caller cancelled while it opens (a loop
    torn down) leaves no connection behind: it is closed on arrival."""
    opening = asyncio.ensure_future(connect(db_path(data_dir)))
    try:
        return await asyncio.shield(opening)
    except asyncio.CancelledError:

        def close_on_arrival(task: asyncio.Task[aiosqlite.Connection]) -> None:
            if not task.cancelled() and task.exception() is None:
                closing = asyncio.ensure_future(task.result().close())
                _closing.add(closing)
                closing.add_done_callback(_closing.discard)

        opening.add_done_callback(close_on_arrival)
        raise


@dataclass
class Delivery:
    """One automatic turn from dispatch to its task's end: what dispatched
    it, the chat's epoch then, its pre-flight, and — once started — its
    generation."""

    item: mail.Ready
    epoch: int
    stop: Preflight
    task: asyncio.Task[None] | None = None
    generation: Generation | None = None


def cancel_answering(request_ids: Collection[str]) -> list[str]:
    """After a commit that withdrew ``request_ids`` (an Undo of the turn
    that asked, a chat deleted): each automatic generation answering one of
    them — by its holder's targets — is cancelled by its id
    (``request_withdrawn``: what it carried waits again, the request stays
    withdrawn). A person's generation is never cancelled: it lands, and its
    landing skips the withdrawn request. → the generation ids cancelled."""
    wanted = set(request_ids)
    if not wanted:
        return []
    cancelled: list[str] = []
    for generation in hub.generations():
        if generation.origin != AUTO:
            continue
        targets = (generation.holder or {}).get("targets") or ()
        if not wanted.intersection(targets):
            continue
        with contextlib.suppress(Stale):
            if hub.cancel(
                generation.conversation_id,
                reason="request_withdrawn",
                generation_id=generation.id,
            ):
                cancelled.append(generation.id)
    return cancelled


class Scheduler:
    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.running: dict[str, Delivery] = {}
        # Chat -> monotonic time before which nothing is dispatched there.
        self.grace_until: dict[str, float] = {}
        # Projects and chats being deleted: nothing dispatched into them.
        self.closing: set[str] = set()
        # Chat -> why its automatic work waits (``PROJECT`` | ``SERVER`` |
        # ``HELD`` | None: its chat is busy or in its grace), as the last
        # pass saw it.
        self.waiting: dict[str, str | None] = {}
        # The admin's cap as the last pass read it, or as a limits PUT set it
        # since (``set_cap``); a delivery's last look reads it too.
        self.cap = 0
        self._cap_sets = 0
        self.stopping = False
        self._event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._timers: set[asyncio.TimerHandle] = set()
        self._key_timer: asyncio.TimerHandle | None = None
        self._unlisten: Callable[[], None] | None = None
        self._last_owner: str | None = None
        self._last_project: dict[str, str] = {}
        self._last_swept = time.monotonic()
        # Owner -> the projects whose queue the feed was last told of.
        self._published: dict[str, set[str]] = {}

    # --- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Begin looking (the lifespan, after the startup pause and the
        upstream client): the first pass runs at once."""
        self._unlisten = hub.listen(on_idle=self._on_idle, on_first_event=self._on_first_event)
        self._last_swept = time.monotonic()
        self._task = asyncio.create_task(self._run())
        self.wake()

    def stop(self) -> None:
        """No new dispatch; the deliveries still in their pre-flight are
        stopped (they put nothing back: nothing was claimed), and the ones
        running are left to the drain — never cancelled here."""
        self.stopping = True
        for delivery in list(self.running.values()):
            delivery.stop.stop("drain")
        for timer in self._timers:
            timer.cancel()
        self._timers.clear()
        if self._key_timer is not None:
            self._key_timer.cancel()
            self._key_timer = None
        if self._unlisten is not None:
            self._unlisten()
            self._unlisten = None
        # The loop ends after the pass it is in (a pass cut mid-read would
        # leave its connection behind).
        self.wake()

    async def wait(self, timeout: float) -> None:
        """Wait, bounded, for the deliveries to end (the drain ends their
        turns) and the loop to stop; a loop still in its pass at the bound is
        cancelled."""
        tasks = {d.task for d in self.running.values() if d.task is not None and not d.task.done()}
        if self._task is not None and not self._task.done():
            tasks.add(self._task)
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
        if self._task is not None and not self._task.done():
            self._task.cancel()

    def wake(self) -> None:
        """Look again soon (sync; from anywhere on the loop)."""
        self._event.set()

    def set_cap(self, cap: int) -> None:
        """The cap just saved (the limits PUT): in force at once — a delivery
        still in its pre-flight starts nothing at 0 — and a pass soon."""
        self.cap = cap
        self._cap_sets += 1
        self.wake()

    def _wake_at(self, delay: float) -> None:
        if self.stopping:
            return
        loop = asyncio.get_running_loop()
        timer: asyncio.TimerHandle | None = None

        def fire() -> None:
            if timer is not None:
                self._timers.discard(timer)
            self.wake()

        timer = loop.call_later(delay, fire)
        self._timers.add(timer)

    # --- deletes -----------------------------------------------------------

    def close(self, *ids: str) -> None:
        """A project or chat is being deleted: nothing is dispatched into it,
        and a delivery in its pre-flight there stops (putting nothing back).
        Called synchronously before the wind-down."""
        self.closing.update(ids)
        for project_id, delivery in list(self.running.items()):
            if project_id in ids or delivery.item.chat in ids:
                delivery.stop.stop("delete")

    def forget(self, *ids: str) -> None:
        """The delete is done (or failed): the ids may be seen again."""
        self.closing.difference_update(ids)
        for chat in ids:
            self.grace_until.pop(chat, None)
            self.waiting.pop(chat, None)
        turns.drop_ends(ids)
        self.wake()

    # --- the project-wide Stop -----------------------------------------------

    def stop_project(self, project_id: str) -> list[str]:
        """The project-wide Stop, once its pause is committed: the running
        automatic turn in the project is cancelled (``project_stop``: it
        gives up on its question, the asker told at once); one still in its
        pre-flight stops, putting nothing back — the pause holds it. → the
        generation ids cancelled."""
        cancelled: list[str] = []
        delivery = self.running.get(project_id)
        if delivery is not None and delivery.generation is None:
            delivery.stop.stop("project_stop")
        for generation in hub.generations():
            if generation.origin != AUTO or generation.project_id != project_id:
                continue
            with contextlib.suppress(Stale):
                if hub.cancel(
                    generation.conversation_id, reason="project_stop", generation_id=generation.id
                ):
                    cancelled.append(generation.id)
        return cancelled

    # --- the hub's listeners -----------------------------------------------

    def _on_idle(self, generation: Generation) -> None:
        if self.stopping:
            return
        self.grace_until[generation.conversation_id] = time.monotonic() + USER_FIRST_GRACE_S
        self._wake_at(USER_FIRST_GRACE_S)

    def _on_first_event(self, generation: Generation) -> None:
        # A person's response is open: its endpoint takes automatic work again.
        if generation.origin == USER:
            self.wake()

    # --- the loop ------------------------------------------------------------

    async def _run(self) -> None:
        while not self.stopping:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._event.wait(), SAFETY_TICK_S)
            self._event.clear()
            if self.stopping:
                return
            # By the clock: wakes more often than the tick never starve it.
            ticked = time.monotonic() - self._last_swept >= SAFETY_TICK_S
            try:
                await self._pass(ticked=ticked)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — the next wake or tick tries again
                logger.error("scheduler pass failed: %s", type(exc).__name__)

    async def _pass(self, *, ticked: bool) -> None:
        """One look: the mode, the stranded sweep (on the tick), the cap, the
        ready work with the chains at their limits paused — all read first —
        then every check and dispatch in one synchronous step."""
        settings = self.app.state.settings
        conn = await _connect(settings.data_dir)
        try:
            if not await modes.project_on(conn):
                await self._mode_off(conn)
                return
            if ticked:
                self._last_swept = time.monotonic()
                await self._sweep_stranded(conn)
            cap_sets = self._cap_sets
            cap = (await limits.in_force(conn, settings))["auto_cap"]
            items = await mail.ready(conn)
            items = await self._pause_spent(conn, items)
            await self._expire_keys(conn)
            items = await self._pause_keyless(conn, items)
            await self._drop_idle_keys(conn)
        finally:
            await conn.close()
        if self._cap_sets == cap_sets:  # else a PUT's, newer than this read
            self.cap = cap
        self._dispatch_ready(items, self.cap)

    async def _pause_spent(
        self, conn: aiosqlite.Connection, items: list[mail.Ready]
    ) -> list[mail.Ready]:
        """Pause each chain whose replies or shared file changes are used up
        (never started with none left), and drop its work."""
        spent: dict[str, str] = {}
        for item in items:
            if item.over_budget:
                spent.setdefault(item.chain, "budget")
            elif item.changes_left <= 0:
                spent.setdefault(item.chain, "changes")
        if not spent:
            return items
        paused: list[str] = []
        for reason in ("budget", "changes"):
            paused += await mail.pause_chains(
                conn, [chain for chain, why in spent.items() if why == reason], reason
            )
        await conn.commit()
        if paused:
            logger.info("automatic replies paused chains=%d", len(paused))
        for owner, project in {
            (item.owner_uid, item.project_id) for item in items if item.chain in spent
        }:
            feed.refresh_project(owner, project)
        return [item for item in items if item.chain not in spent]

    # --- chain keys (encrypted projects) ------------------------------------

    async def _expire_keys(self, conn: aiosqlite.Connection) -> None:
        """Chain keys past their deadline: dropped, the running delivery of
        each cancelled (put back to wait), the chain paused ``key``."""
        late = keyring.expired_chains()
        for found in late:
            self.stop_key(found.project_id, chain_id=found.chain_id)
        await self._pause_key(conn, [found.chain_id for found in late])
        for owner, project in await mail.chain_owners(conn, [f.chain_id for f in late]):
            feed.refresh_project(owner, project)
        wait = keyring.next_deadline()
        if wait is not None:
            self._key_timer_at(wait)

    async def _pause_keyless(
        self, conn: aiosqlite.Connection, items: list[mail.Ready]
    ) -> list[mail.Ready]:
        """An encrypted project's work runs only under its chain's key: work
        whose chain has none pauses it (``key``) instead."""
        keep: list[mail.Ready] = []
        keyless: list[str] = []
        for item in items:
            if codec.is_encrypted(item.project_id):
                found = keyring.chain_key(item.chain)
                if found is None or found.project_id != item.project_id:
                    keyless.append(item.chain)
                    continue
            keep.append(item)
        await self._pause_key(conn, keyless)
        return keep

    async def _pause_key(self, conn: aiosqlite.Connection, chain_ids: list[str]) -> None:
        if not chain_ids:
            return
        paused = await mail.pause_chains(conn, chain_ids, "key")
        await conn.commit()
        if paused:
            logger.info("automatic replies paused for their key chains=%d", len(paused))
            for owner, project in await mail.chain_owners(conn, paused):
                feed.refresh_project(owner, project)

    async def _drop_idle_keys(self, conn: aiosqlite.Connection) -> None:
        """A chain key goes once automatic work can no longer carry its chain
        on (done, waiting on the user, or paused) and nothing of it runs."""
        armed = [found.chain_id for found in keyring.armed()]
        if not armed:
            return
        running = {delivery.item.chain for delivery in self.running.values()}
        busy = await mail.chains_with_work(conn, armed)
        dropped = [
            chain_id for chain_id in armed if chain_id not in busy and chain_id not in running
        ]
        for chain_id in dropped:
            keyring.drop_chain(chain_id)
        for owner, project in await mail.chain_owners(conn, dropped):
            feed.refresh_project(owner, project)

    def _key_timer_at(self, delay: float) -> None:
        if self._key_timer is not None:
            self._key_timer.cancel()
        self._key_timer = asyncio.get_running_loop().call_later(delay + 0.05, self.wake)

    def stop_key(self, project_id: str, *, chain_id: str | None = None) -> list[str]:
        """The project's key left the server (a Lock, a password change, its
        delete) or one chain's deadline passed: the running automatic turn
        of the project (of that chain) is cancelled — removed whole, its
        question put back to wait, its chain paused ``key``; one still in
        its pre-flight stops. → the generation ids cancelled."""
        cancelled: list[str] = []
        delivery = self.running.get(project_id)
        if delivery is None or (chain_id is not None and delivery.item.chain != chain_id):
            return cancelled
        if delivery.generation is None:
            delivery.stop.stop("key")
            return cancelled
        generation = delivery.generation
        with contextlib.suppress(Stale):
            if hub.cancel(generation.conversation_id, reason="key", generation_id=generation.id):
                cancelled.append(generation.id)
        return cancelled

    def _dispatch_ready(self, items: list[mail.Ready], cap: int) -> None:
        """Sync from the first check to each dispatch: no await between them."""
        now = time.monotonic()
        waiting: dict[str, str | None] = {}
        for project_items in self._round_robin(items):
            project = project_items[0].project_id
            if self.stopping or project in self.closing:
                continue
            if project not in self.running and len(self.running) < cap:
                for item in project_items:
                    if (
                        item.chat in self.closing
                        or hub.busy(item.chat)
                        or now < self.grace_until.get(item.chat, 0.0)
                        or hub.user_pending_on(item.endpoint_id)
                    ):
                        continue
                    self._dispatch(item)
                    break
            running = self.running.get(project)
            for item in project_items:
                if running is not None and running.item.chat == item.chat:
                    continue
                if cap <= 0:
                    waiting[item.chat] = HELD
                elif running is not None:
                    waiting[item.chat] = PROJECT
                elif len(self.running) >= cap:
                    waiting[item.chat] = SERVER
                else:
                    waiting[item.chat] = None
        self.waiting = waiting
        self._publish(items)

    def _round_robin(self, items: Iterable[mail.Ready]) -> list[list[mail.Ready]]:
        """Each project's work (oldest first), the projects in turn across
        owners — the owner after the one served last first, then each
        owner's projects from the one after its last."""
        owners: dict[str, dict[str, list[mail.Ready]]] = {}
        for item in items:
            owners.setdefault(item.owner_uid, {}).setdefault(item.project_id, []).append(item)
        order = sorted(owners)
        if self._last_owner in owners:
            at = order.index(self._last_owner) + 1
            order = order[at:] + order[:at]
        rounds: list[list[list[mail.Ready]]] = []
        for owner in order:
            projects = list(owners[owner])
            last = self._last_project.get(owner)
            if last in owners[owner]:
                at = projects.index(last) + 1
                projects = projects[at:] + projects[:at]
            rounds.append([owners[owner][project] for project in projects])
        return [
            work
            for turn in itertools.zip_longest(*rounds)
            for work in turn
            if work is not None
        ]

    def _publish(self, items: list[mail.Ready]) -> None:
        """Each project's queue to its owner's feed: how many chats wait and
        why (``HELD`` if any of them is, else ``PROJECT``, else ``SERVER``);
        a project with nothing waiting any more, 0."""
        counts: dict[tuple[str, str], int] = {}
        for item in items:
            key = (item.owner_uid, item.project_id)
            counts.setdefault(key, 0)
            if item.chat in self.waiting:
                counts[key] += 1
        published: dict[str, set[str]] = {}
        for (owner, project), queued in counts.items():
            if not queued:
                continue
            causes = {self.waiting.get(item.chat) for item in items if item.project_id == project}
            cause = next((c for c in (HELD, PROJECT, SERVER) if c in causes), None)
            feed.set_queue(owner, project, queued, cause)
            published.setdefault(owner, set()).add(project)
        for owner, projects in self._published.items():
            for project in projects - published.get(owner, set()):
                feed.set_queue(owner, project, 0, None)
        self._published = published

    def _dispatch(self, item: mail.Ready) -> None:
        # The epoch and the pre-flight in the same synchronous step as the
        # checks: an Undo after this moves the epoch, and a person's send
        # after this stops the pre-flight.
        delivery = Delivery(
            item, hub.epoch(item.chat), hub.begin_preflight(item.chat, automatic=True)
        )
        self.running[item.project_id] = delivery
        self._last_owner = item.owner_uid
        self._last_project[item.owner_uid] = item.project_id
        work = self._deliver(delivery)
        if codec.is_encrypted(item.project_id):
            found = keyring.chain_key(item.chain)
            if found is None or found.project_id != item.project_id:
                work.close()
                del self.running[item.project_id]
                hub.end_preflight(item.chat, delivery.stop)
                self.wake()
                return
            work = keyring.under_chain(work, found)
        task = asyncio.ensure_future(work)
        delivery.task = task
        task.add_done_callback(functools.partial(self._release, delivery))

    def _release(self, delivery: Delivery, task: asyncio.Task[None]) -> None:
        # However the delivery ended: its slot is free, look again.
        if self.running.get(delivery.item.project_id) is delivery:
            del self.running[delivery.item.project_id]
        hub.end_preflight(delivery.item.chat, delivery.stop)
        if not task.cancelled() and task.exception() is not None:
            logger.error(
                "automatic delivery to %s failed: %s",
                delivery.item.chat,
                type(task.exception()).__name__,
            )
            self._retry_later(delivery.item.chat)  # never a tight loop of failures
        self.wake()

    def _retry_later(self, chat: str) -> None:
        self.grace_until[chat] = time.monotonic() + RETRY_AFTER_S
        self._wake_at(RETRY_AFTER_S)

    # --- one delivery --------------------------------------------------------

    async def _deliver(self, delivery: Delivery) -> None:
        item = delivery.item
        data_dir = self.app.state.settings.data_dir
        plan: turnrun.TurnPlan | None = None
        conn = await _connect(data_dir)
        try:
            cursor = await conn.execute(
                "SELECT * FROM conversations WHERE id = ? AND user_uid = ?",
                (item.chat, item.owner_uid),
            )
            conversation = await cursor.fetchone()
            if conversation is None or delivery.stop.is_set():
                pass
            else:
                try:
                    plan = await turnrun.plan_turn(
                        self.app,
                        conn,
                        conversation,
                        delivery.stop,
                        uid=item.owner_uid,
                        dispatch=turnrun.Dispatch(item.dispatching, delivery.epoch),
                    )
                except turnrun.Refusal as refused:
                    await self._refused(delivery, refused)
                    return
        finally:
            await conn.close()
        if conversation is None:
            return
        # From here to hub.start: synchronous, the last look.
        if delivery.stop.is_set():
            await self._stopped(delivery, plan.target if plan is not None else item.target)
            return
        if plan is None or self.stopping or {item.chat, item.project_id} & self.closing:
            return
        if self.cap <= 0:
            return  # held since dispatch: waits again, nothing claimed
        held = hub.get(item.chat)
        if (held is not None and not held.done) or hub.user_preflight(item.chat):
            return  # the person's goes first; looked at again after it
        hub.end_preflight(item.chat, delivery.stop)
        try:
            generation = hub.start(
                item.chat,
                functools.partial(turnrun.run_turn, plan),
                origin=AUTO,
                uid=item.owner_uid,
                project_id=item.project_id,
                endpoint_id=conversation["endpoint_id"],
                holder=plan.auto_holder(),
            )
        except AlreadyGenerating:
            return
        delivery.generation = generation
        logger.info(
            "automatic turn started conversation=%s project=%s dispatching=%s work=%s",
            item.chat,
            item.project_id,
            item.dispatching,
            plan.work,
        )
        # Waited on, never awaited: cancelling this must never cancel the turn.
        assert generation._task is not None
        await asyncio.wait({generation._task})
        outcome = plan.holder.get("auto_outcome")
        if outcome == "aborted":
            self._retry_later(item.chat)
        elif outcome is None and generation.cancel_reason in _GIVE_UP:
            # Stopped before its first step (the hub reaped it, nothing
            # written): given up on as a Stop of the turn is.
            await self._settle(item, self._give_up(item, plan.target, "stopped"))
        elif (pending := plan.holder.pop("pending_settle", None)) is not None:
            # Its end, whose own transaction failed, tried once more.
            await self._settle(item, pending)

    async def _stopped(self, delivery: Delivery, target: str | None) -> None:
        """A delivery's pre-flight stopped. By the person's Stop (``stop``):
        given up on as a Stop of the turn would — the question held for a
        hand answer, its asker told at once. Anything else (a person's send,
        a delete, the project's Stop, shutdown) puts nothing back: nothing
        was claimed."""
        item = delivery.item
        if delivery.stop.reason != "stop":
            return
        await self._settle(item, self._give_up(item, target, "stopped"))

    @staticmethod
    def _give_up(item: mail.Ready, target: str | None, code: str) -> Callable[..., Any]:
        """A give-up in the pre-flight, nothing claimed: what the turn
        would have taken is held."""
        return functools.partial(
            mail.give_up,
            conversation_id=item.chat,
            dispatching=item.dispatching,
            targets=[target] if target else [],
            code=code,
        )

    async def _refused(self, delivery: Delivery, refused: turnrun.Refusal) -> None:
        """A turn's pre-flight refused an automatic turn: nothing was claimed.
        Its model down, the conversation out of room or too heavy — its
        question fails as if its model had failed (the asker told at once);
        a chain found with no file changes left pauses; anything passing (a
        sweep that failed, the piece taken meanwhile) is tried again later."""
        item = delivery.item
        code = _FAILURES.get(refused.code)
        logger.info(
            "automatic turn for conversation %s refused in its pre-flight: %s",
            item.chat,
            refused.code,
        )
        if delivery.stop.is_set():
            await self._stopped(delivery, item.target)
            return
        if code is not None:
            await self._settle(item, self._give_up(item, item.target, code))
            return
        if refused.code == "changes_used_up":
            await self._settle(
                item, functools.partial(mail.pause_chains, chain_ids=[item.chain], reason="changes")
            )
            return
        self._retry_later(item.chat)

    async def _settle(self, item: mail.Ready, change: Callable[..., Any]) -> None:
        """``change(conn)`` in a transaction of its own, then the feed and a wake."""
        conn = await _connect(self.app.state.settings.data_dir)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                await change(conn)
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
        finally:
            await conn.close()
        feed.refresh_project(item.owner_uid, item.project_id)
        self.wake()

    # --- the mode, the tick ----------------------------------------------------

    async def _mode_off(self, conn: aiosqlite.Connection) -> None:
        """Project Mode is off: every automatic turn and pre-flight stops,
        and what waits pauses (``mode_off``) — turning it back on starts
        nothing."""
        for delivery in list(self.running.values()):
            delivery.stop.stop("mode_off")
        for generation in hub.generations():
            if generation.origin == AUTO:
                with contextlib.suppress(Stale):
                    hub.cancel(
                        generation.conversation_id, reason="mode_off", generation_id=generation.id
                    )
        paused = await mail.pause_waiting(conn, "mode_off")
        await conn.commit()
        for owner, project in set(paused):
            feed.refresh_project(owner, project)
        if paused:
            logger.info("automatic replies paused by Project Mode off: chains=%d", len(paused))
        self.waiting = {}
        self._publish([])

    async def _sweep_stranded(self, conn: aiosqlite.Connection) -> None:
        """A chat holding delivered mail with no generation or pre-flight (a
        rollback that failed) is swept as a person's pre-flight would, a
        lone automatic start row included, and the end the failed rollback
        meant applied with it."""
        async with conn.execute(
            "SELECT DISTINCT recipient_id FROM mail WHERE state = 'delivered'"
            " AND recipient_id IS NOT NULL"
        ) as cursor:
            chats = [row[0] for row in await cursor.fetchall()]
        for chat in chats:
            if hub.busy(chat):
                continue
            try:
                # No generation or pre-flight here, asked again under the
                # write lock: a lone automatic start row is no live turn's.
                await turns.sweep_unfinished(
                    conn, self.app.state.settings.data_dir, chat, running=hub.busy, lone_auto=True
                )
            except Exception as exc:  # noqa: BLE001 — the next tick tries again
                logger.warning(
                    "stranded mail of conversation %s not swept: %s", chat, type(exc).__name__
                )
