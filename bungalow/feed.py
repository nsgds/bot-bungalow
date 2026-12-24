"""The activity feed: what is happening in a person's chats, live — one
stream per signed-in tab, covering every chat and project of its user, open
whenever Project Mode is on (``routes.feed``).

A stream's first frame is a ``snapshot``; deltas follow::

    {"type": "snapshot",
     "projects": {project_id: {"running": Running | None,
                               "queued": int, "cause": str | None,
                               "auto_paused": str | None,
                               "paused": [Paused], "needs_you": int,
                               "key_until": str | None}},
     "chats": {chat_id: {"project": project_id | None,
                         "busy": "user" | "auto" | None,
                         "generation_id": str | None,
                         "kind": "send" | "compaction" | None,
                         "for": For | None, "work": str | None,
                         "since": str | None,
                         "unread": bool,
                         "waiting_requests": int, "waiting_answers": int}}}
    {"type": "turn_started", "project", "chat", "generation_id",
     "origin": "user" | "auto", "kind", "title", "for", "work", "reply",
     "since", "send_id"}
    {"type": "turn_ended", "project", "chat", "generation_id", "origin",
     "kind", "outcome": "done" | "compacted" | "cancelled" | "error",
     "error": str}             # error: only with outcome "error"
    {"type": "chat", "project", "chat", "unread", "waiting_requests",
     "waiting_answers"}        # a chat's marks, whole, when they change
    {"type": "project", "project", "auto_paused", "paused", "needs_you",
     "key_until"}
                               # a project's pauses, whole, when they change
    {"type": "queue", "project", "queued", "cause"}
    {"type": "files", "project"}   # the project's files changed
    {"type": "locked", "project"}  # every browser's unlock of it ended
    {"type": "resync"}         # the stream fell behind and ends: re-snapshot

``send_id`` on ``turn_started`` is the id the person's client gave that
send or Compact, so the tab that sent it knows the turn as its own (null
when none, and for an automatic turn).

``Running`` is ``{chat, title, generation_id, for, work, reply, since}``
for the project's running automatic turn (``title``: its chat's). ``title``,
``for``, ``work`` and ``reply`` come from the generation's ``holder`` as the
automatic turn set them (``for``: the chat it answers or reads from, ``{id,
number, title, kind}``, ``kind`` its work; ``work``: ``answering`` |
``continuing``; ``reply``: ``{n, of}``), else null. ``Paused`` is a paused
chain: ``{chain, reason, first_words, used, budget, changes,
changes_allowed, seconds, hidden, more}`` (``more``: what Allow adds —
``hop_budget`` at a ``budget`` pause, ``max_file_changes`` at a ``changes``
one, else null). ``needs_you`` counts the questions held back for the
person (failed or returned), waiting or taken up. ``key_until`` (ISO UTC):
while an encrypted project's key is held on the server for its automatic
replies, the latest deadline of its chain keys; else null. An encrypted
project's ``first_words`` is null (the feed holds no key). ``queued`` and ``cause``
(``project`` | ``server`` | ``held``) are the scheduler's, set with
``set_queue``. A snapshot lists only projects and chats with something to
show; a chat or project it leaves out has the defaults (nothing running,
nothing queued or paused, read, nothing waiting).

Unread: a turn that landed (an answer row — an assistant row that is not a
tool call — or a kept end's marked row) or mail queued or delivered to the
chat after its ``seen_at`` — which only the seen route moves, never
``updated_at`` — or, never seen, after its creation. So every
``turn_ended`` with ``outcome`` ``done`` leaves its chat unread until seen,
and no other outcome does by itself.

Everything is published after the commit it reports, never inside a
transaction: ``turn_started``/``turn_ended`` from the hub's listeners, the
marks and pauses by re-reading the database (``refresh``,
``refresh_project``; coalesced per person, and only while that person has a
stream open), a deleted chat or project back to the defaults
(``chats_gone``, ``project_gone``), ``queue`` by the scheduler, ``files``
by what changed them (``files_changed``: a turn's writes as each step
commits them, and again once they are kept or taken back; an Undo's; the
Files tab seen, which clears its marks).
Events carry counts, ids, the owner's own titles and the opening words of
their own message that started a paused run of replies (``first_words``) —
never a message's body — and go to their owner only. Each stream has a
bounded queue; one that falls ``QUEUE_MAX`` behind gets ``resync`` and
ends, and the client re-reads the snapshot; what a new stream's own
snapshot finds is never queued to it again. A ``: ping`` comment every
``PING_S`` keeps proxies open, and a stream ends at the first ping after
Project Mode goes off. ``close`` ends every stream at shutdown.

In-process, like the stream hub: one feed per process (``feed``).
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Iterable, Mapping
from pathlib import Path
from typing import Any

import aiosqlite

from bungalow import codec, keyring, limits, mail, modes
from bungalow.config import Settings
from bungalow.db import connect, db_path
from bungalow.log import logger
from bungalow.streamhub import AUTO, Generation, hub

QUEUE_MAX = 256
PING_S = 20.0
TERMINALS = frozenset({"done", "compacted", "cancelled", "error"})
QUEUE_CAUSES = frozenset({"project", "server", "held"})

_NO_MARKS: dict[str, Any] = {"unread": False, "waiting_requests": 0, "waiting_answers": 0}


def _no_pauses() -> dict[str, Any]:
    return {"auto_paused": None, "paused": [], "needs_you": 0, "key_until": None}


_UNREAD = (
    "(EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = c.id"
    " AND ((m.role = 'assistant' AND m.tool_calls IS NULL) OR m.turn_end IS NOT NULL)"
    " AND m.created_at > COALESCE(c.seen_at, c.created_at))"
    " OR EXISTS (SELECT 1 FROM mail x WHERE x.recipient_id = c.id"
    " AND x.state IN ('queued', 'delivered', 'read', 'answered')"
    " AND MAX(COALESCE(x.queued_at, ''), COALESCE(x.delivered_at, ''))"
    " > COALESCE(c.seen_at, c.created_at)))"
)


def frame(event: dict[str, Any]) -> str:
    return f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"


def _marks(row: aiosqlite.Row, counts: dict[str, dict[str, int]]) -> dict[str, Any]:
    waiting = counts.get(row["id"], {"requests": 0, "answers": 0})
    return {
        "unread": bool(row["unread"]),
        "waiting_requests": waiting["requests"],
        "waiting_answers": waiting["answers"],
    }


async def chat_marks(
    conn: aiosqlite.Connection,
    uid: str,
    *,
    projects: Iterable[str] | None = None,
    chats: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """``{chat_id: {project, unread, waiting_requests, waiting_answers}}``
    for the person's chats in ``projects`` and ``chats`` — every chat of
    theirs when both are None. The counts are the project chat list's
    (``mail.waiting_counts``)."""
    sql = (
        f"SELECT c.id, c.project_id, {_UNREAD} AS unread FROM conversations c"
        " WHERE c.user_uid = ?"
    )
    params: list[Any] = [uid]
    if projects is not None or chats is not None:
        project_ids = list(dict.fromkeys(projects or ()))
        chat_ids = list(dict.fromkeys(chats or ()))
        if not project_ids and not chat_ids:
            return {}
        sql += (
            f" AND (c.project_id IN ({','.join('?' * len(project_ids))})"
            f" OR c.id IN ({','.join('?' * len(chat_ids))}))"
        )
        params += project_ids + chat_ids
    async with conn.execute(sql, params) as cursor:
        rows = await cursor.fetchall()
    counts: dict[str, dict[str, int]] = {}
    for project_id in dict.fromkeys(row["project_id"] for row in rows if row["project_id"]):
        counts.update(await mail.waiting_counts(conn, project_id, uid))
    return {row["id"]: {"project": row["project_id"], **_marks(row, counts)} for row in rows}


async def project_pauses(
    conn: aiosqlite.Connection,
    uid: str,
    projects: Iterable[str] | None = None,
    *,
    settings: Settings,
) -> dict[str, dict[str, Any]]:
    """``{project_id: {auto_paused, paused, needs_you, key_until}}`` for the person's
    projects (all of them when ``projects`` is None); ``settings`` gives the
    limits in force, for what Allow adds (``more``)."""
    where = "owner_uid = ?"
    params: list[Any] = [uid]
    if projects is not None:
        ids = list(dict.fromkeys(projects))
        if not ids:
            return {}
        where += f" AND {{column}} IN ({','.join('?' * len(ids))})"
        params += ids
    out: dict[str, dict[str, Any]] = {}
    async with conn.execute(
        f"SELECT id, auto_paused FROM projects WHERE {where.format(column='id')}", params
    ) as cursor:
        for row in await cursor.fetchall():
            armed = [found.until for found in keyring.armed(row["id"])]
            out[row["id"]] = {
                **_no_pauses(),
                "auto_paused": row["auto_paused"],
                "key_until": max(armed) if armed else None,
            }
    async with conn.execute(
        "SELECT id, project_id, paused, first_words, used, budget, changes, changes_allowed,"
        " seconds, banner_hidden_at FROM mail_chains"
        f" WHERE {where.format(column='project_id')} AND paused IS NOT NULL"
        " ORDER BY created_at, rowid",
        params,
    ) as cursor:
        rows = [row for row in await cursor.fetchall() if row["project_id"] in out]
    caps: dict[str, int] = {}
    if any(row["paused"] in ("budget", "changes") for row in rows):
        caps = await limits.in_force(conn, settings)
    for row in rows:
        out[row["project_id"]]["paused"].append(
            {
                "chain": row["id"],
                "reason": row["paused"],
                "first_words": None
                if codec.is_encrypted(row["project_id"])
                else row["first_words"],
                "used": row["used"],
                "budget": row["budget"],
                "changes": row["changes"],
                "changes_allowed": row["changes_allowed"],
                "seconds": row["seconds"],
                "hidden": row["banner_hidden_at"] is not None,
                "more": mail.allowed_more(row["paused"], caps) if caps else None,
            }
        )
    # A question held back for the person: waiting (failed or returned), or
    # taken up and then given up (failed, still read).
    async with conn.execute(
        "SELECT project_id, COUNT(*) AS n FROM mail"
        f" WHERE {where.format(column='project_id')} AND kind = 'request'"
        " AND state IN ('queued', 'read') AND hold IS NOT NULL AND recipient_id IS NOT NULL"
        " GROUP BY project_id",
        params,
    ) as cursor:
        for row in await cursor.fetchall():
            if row["project_id"] in out:
                out[row["project_id"]]["needs_you"] = int(row["n"])
    return out


def holder_for(holder: Mapping[str, Any] | None, *, titled: bool) -> dict[str, Any] | None:
    """Whom an automatic reply is for, as the detail, the feed and the
    refusals name it: ``{id, number, title, kind}`` (``kind``: its work,
    ``answering`` | ``continuing``), or None. ``titled`` False: the title is
    null, for whoever holds no key to an encrypted project."""
    holder = holder or {}
    if holder.get("for") is None:
        return None
    out = {**holder["for"], "kind": holder.get("kind")}
    if not titled:
        out["title"] = None
    return out


def _holder_fields(generation: Generation) -> dict[str, Any]:
    holder = generation.holder or {}
    sealed = codec.is_encrypted(getattr(generation, "project_id", None))
    return {
        "title": None if sealed else holder.get("title"),
        "for": holder_for(holder, titled=not sealed),
        "work": holder.get("kind"),
        "reply": holder.get("reply"),
    }


def _outcome(generation: Generation) -> dict[str, Any]:
    last = generation.events[-1] if generation.events else None
    kind = last.get("type") if last is not None else None
    if kind not in TERMINALS:
        return {"outcome": "error", "error": "internal"}
    if kind == "error":
        return {"outcome": "error", "error": last.get("error") or "internal"}
    return {"outcome": kind}


class Subscriber:
    """One open stream: its person, the app settings its re-reads use (the
    data dir, the limits' defaults), and a bounded queue of events (``None``
    wakes it to look at its flags)."""

    def __init__(self, uid: str, settings: Settings) -> None:
        self.uid = uid
        self.settings = settings
        self.data_dir: Path = settings.data_dir
        self.queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(QUEUE_MAX)
        self.overflowed = False
        self.closed = False


class Feed:
    def __init__(self) -> None:
        self._subscribers: dict[str, set[Subscriber]] = {}
        # Per person, what was last published (defaults left out), so a
        # re-read sends only what changed.
        self._chats: dict[str, dict[str, dict[str, Any]]] = {}
        self._projects: dict[str, dict[str, dict[str, Any]]] = {}
        self._queues: dict[str, dict[str, dict[str, Any]]] = {}
        # Re-reads waiting, per person: projects and chats.
        self._dirty: dict[str, tuple[set[str], set[str]]] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}

    # --- streams ---------------------------------------------------------

    def subscribe(self, uid: str, settings: Settings) -> Subscriber:
        subscriber = Subscriber(uid, settings)
        self._subscribers.setdefault(uid, set()).add(subscriber)
        return subscriber

    def unsubscribe(self, subscriber: Subscriber) -> None:
        subscribers = self._subscribers.get(subscriber.uid)
        if subscribers is None:
            return
        subscribers.discard(subscriber)
        if not subscribers:
            del self._subscribers[subscriber.uid]
            self._forget(subscriber.uid)

    def listening(self, uid: str) -> bool:
        return bool(self._subscribers.get(uid))

    def _forget(self, uid: str) -> None:
        # With no stream open nothing needs diffs: the next snapshot reads
        # afresh. The scheduler's queue state stays; it is not re-readable.
        self._chats.pop(uid, None)
        self._projects.pop(uid, None)
        self._dirty.pop(uid, None)

    def publish(
        self, uid: str, event: dict[str, Any], *, exclude: Subscriber | None = None
    ) -> None:
        """Hand ``event`` to every open stream of ``uid`` (but ``exclude``);
        never awaits. A stream whose queue is full is dropped: it sends
        ``resync`` and ends."""
        for subscriber in list(self._subscribers.get(uid, ())):
            if subscriber.overflowed or subscriber.closed or subscriber is exclude:
                continue
            try:
                subscriber.queue.put_nowait(event)
            except asyncio.QueueFull:
                subscriber.overflowed = True
                self._subscribers[uid].discard(subscriber)
                logger.warning("activity feed for %s fell behind: resync", uid)
        if uid in self._subscribers and not self._subscribers[uid]:
            del self._subscribers[uid]
            self._forget(uid)

    def close(self) -> None:
        """End every stream (shutdown). A re-read under way finishes its
        read, closes its connection and publishes nothing."""
        for subscribers in list(self._subscribers.values()):
            for subscriber in subscribers:
                subscriber.closed = True
                with contextlib.suppress(asyncio.QueueFull):
                    subscriber.queue.put_nowait(None)
        self._subscribers.clear()
        self._chats.clear()
        self._projects.clear()
        self._dirty.clear()
        self._queues.clear()

    async def settled(self, timeout: float = 5.0) -> None:
        """Wait, bounded, for the re-reads under way."""
        workers = [worker for worker in self._workers.values() if not worker.done()]
        if workers:
            await asyncio.wait(workers, timeout=timeout)

    async def stream(self, uid: str, settings: Settings) -> AsyncIterator[str]:
        """The SSE frames of one stream: subscribed first, so nothing
        published while the snapshot is read is lost (a delta already in
        the snapshot applies again harmlessly), then the snapshot, then
        every delta, with a ping when quiet. What the snapshot itself finds
        changed goes to the person's other streams, never to this one: its
        queue holds only what happens after."""
        data_dir = settings.data_dir
        subscriber = self.subscribe(uid, settings)
        try:
            # At once, as a reply's stream: the page may then judge its silence.
            yield ": ping\n\n"
            conn = await _open(data_dir)
            try:
                first = await self.snapshot(conn, uid, settings, exclude=subscriber)
            finally:
                await conn.close()
            yield frame(first)
            while True:
                if subscriber.closed:
                    return
                if subscriber.overflowed:
                    yield frame({"type": "resync"})
                    return
                try:
                    event = await asyncio.wait_for(subscriber.queue.get(), PING_S)
                except TimeoutError:
                    if not await _project_mode_on(data_dir):
                        return
                    yield ": ping\n\n"
                    continue
                if event is not None and not subscriber.overflowed:
                    yield frame(event)
        finally:
            self.unsubscribe(subscriber)

    # --- the snapshot ----------------------------------------------------

    async def snapshot(
        self,
        conn: aiosqlite.Connection,
        uid: str,
        settings: Settings,
        *,
        exclude: Subscriber | None = None,
    ) -> dict[str, Any]:
        """Everything a new stream starts from (see the module docstring).
        What it finds changed since the last delta is also published, so
        another open stream of the same person catches up (``exclude``: the
        stream this snapshot is for)."""
        live = [g for g in hub.generations() if g.uid == uid]
        queues = {project: dict(state) for project, state in self._queues.get(uid, {}).items()}
        marks = await chat_marks(conn, uid)
        pauses = await project_pauses(conn, uid, settings=settings)
        self._publish_changes(uid, marks, pauses, complete=True, exclude=exclude)

        chats: dict[str, dict[str, Any]] = {}
        for chat_id, found in marks.items():
            if any(found[key] != _NO_MARKS[key] for key in _NO_MARKS):
                chats[chat_id] = {**_idle_chat(found["project"]), **found}
        projects: dict[str, dict[str, Any]] = {}

        def project(project_id: str) -> dict[str, Any]:
            if project_id not in projects:
                projects[project_id] = {
                    "running": None,
                    "queued": 0,
                    "cause": None,
                    **pauses.get(project_id, _no_pauses()),
                }
            return projects[project_id]

        for generation in live:
            entry = chats.setdefault(
                generation.conversation_id,
                {**_idle_chat(generation.project_id), **_NO_MARKS},
            )
            held = _holder_fields(generation)
            entry.update(
                {
                    "busy": generation.origin,
                    "generation_id": generation.id,
                    "kind": generation.kind,
                    "for": held["for"],
                    "work": held["work"],
                    "since": generation.started_at.isoformat(),
                }
            )
            if generation.origin == AUTO and generation.project_id is not None:
                project(generation.project_id)["running"] = {
                    "chat": generation.conversation_id,
                    "generation_id": generation.id,
                    **held,
                    "since": generation.started_at.isoformat(),
                }
        for project_id, state in pauses.items():
            if state != _no_pauses():
                project(project_id)
        for project_id, state in queues.items():
            if project_id in pauses:
                project(project_id).update(state)
        return {"type": "snapshot", "projects": projects, "chats": chats}

    # --- re-reads --------------------------------------------------------

    def refresh(
        self, uid: str, *, project_id: str | None = None, chats: Iterable[str] = ()
    ) -> None:
        """Re-read, soon and once for a burst, the marks of every chat in
        ``project_id`` (and that project's pauses) and of ``chats``, and
        publish what changed. Nothing while the person has no stream."""
        if not self.listening(uid):
            return
        projects, chat_ids = self._dirty.setdefault(uid, (set(), set()))
        if project_id is not None:
            projects.add(project_id)
        chat_ids.update(chats)
        worker = self._workers.get(uid)
        if worker is None or worker.done():
            self._workers[uid] = asyncio.ensure_future(self._work(uid))

    def refresh_project(self, uid: str, project_id: str) -> None:
        """A project's pauses or held questions changed (and so may its
        chats' marks)."""
        self.refresh(uid, project_id=project_id)

    def project_locked(self, uid: str, project_id: str) -> None:
        """Every browser's unlock ended: each open page reads the project again."""
        self.publish(uid, {"type": "locked", "project": project_id})

    async def _work(self, uid: str) -> None:
        try:
            while self._dirty.get(uid):
                await asyncio.sleep(0)  # let a burst of refreshes gather
                dirty = self._dirty.pop(uid, None)
                subscribers = self._subscribers.get(uid)
                if dirty is None or not subscribers:
                    return
                projects, chats = dirty
                settings = next(iter(subscribers)).settings
                conn = await _open(settings.data_dir)
                try:
                    marks = await chat_marks(conn, uid, projects=projects, chats=chats)
                    pauses = (
                        await project_pauses(conn, uid, projects, settings=settings)
                        if projects
                        else {}
                    )
                finally:
                    await conn.close()
                if self.listening(uid):
                    self._publish_changes(uid, marks, pauses)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a failed re-read waits for the next
            logger.error("activity feed re-read for %s failed: %s", uid, type(exc).__name__)
        finally:
            if self._workers.get(uid) is asyncio.current_task():
                del self._workers[uid]

    def _publish_changes(
        self,
        uid: str,
        marks: dict[str, dict[str, Any]],
        pauses: dict[str, dict[str, Any]],
        *,
        complete: bool = False,
        exclude: Subscriber | None = None,
    ) -> None:
        """Publish each chat's marks and project's pauses that differ from
        what was last published (to every stream but ``exclude``), and
        remember them. ``complete``: the re-read covered everything, so what
        was remembered and is no longer there went back to the defaults."""
        known_chats = self._chats.setdefault(uid, {})
        known_projects = self._projects.setdefault(uid, {})
        if complete:
            for chat_id, found in list(known_chats.items()):
                if chat_id not in marks:
                    marks[chat_id] = {"project": found["project"], **_NO_MARKS}
            for project_id in list(known_projects):
                pauses.setdefault(project_id, _no_pauses())
        for chat_id, found in marks.items():
            quiet = {"project": found["project"], **_NO_MARKS}
            if known_chats.get(chat_id, quiet) != found:
                self.publish(uid, {"type": "chat", "chat": chat_id, **found}, exclude=exclude)
            if found == quiet:
                known_chats.pop(chat_id, None)
            else:
                known_chats[chat_id] = found
        for project_id, state in pauses.items():
            if known_projects.get(project_id, _no_pauses()) != state:
                self.publish(
                    uid, {"type": "project", "project": project_id, **state}, exclude=exclude
                )
            if state == _no_pauses():
                known_projects.pop(project_id, None)
            else:
                known_projects[project_id] = state

    # --- the scheduler's state ---------------------------------------------

    def set_queue(self, uid: str, project_id: str, queued: int, cause: str | None) -> None:
        """The scheduler's word on a project: how many automatic replies
        wait there and why (``project``: another runs in it; ``server``: the
        app-wide cap is reached; ``held``: that cap is 0, so nothing starts).
        Published when it changes."""
        if cause is not None and cause not in QUEUE_CAUSES:
            raise ValueError(f"unknown queue cause {cause!r}")
        state = {"queued": max(0, queued), "cause": cause if queued > 0 else None}
        known = self._queues.setdefault(uid, {})
        if known.get(project_id, {"queued": 0, "cause": None}) == state:
            return
        if state["queued"]:
            known[project_id] = state
        else:
            known.pop(project_id, None)
            if not known:
                del self._queues[uid]
        self.publish(uid, {"type": "queue", "project": project_id, **state})

    def files_changed(self, uid: str, project_id: str) -> None:
        """A project's files changed without the person's own file page
        doing it (a turn's step committing writes, the turn kept or taken
        back; an Undo's revert), or its marks did (the Files tab seen): its
        open file views re-read."""
        self.publish(uid, {"type": "files", "project": project_id})

    # --- deletes -----------------------------------------------------------

    def chats_gone(self, uid: str, chat_ids: Iterable[str], project_id: str | None) -> None:
        """After a delete's commit: each chat back to the defaults, and
        forgotten (a re-read finds nothing to say it went)."""
        if not self.listening(uid):
            return
        known = self._chats.get(uid, {})
        for chat_id in chat_ids:
            known.pop(chat_id, None)
            self.publish(
                uid, {"type": "chat", "chat": chat_id, "project": project_id, **_NO_MARKS}
            )

    def project_gone(self, uid: str, project_id: str, chat_ids: Iterable[str]) -> None:
        """After a project delete's commit: its chats and its pauses back to
        the defaults, its queue emptied, all forgotten."""
        self.chats_gone(uid, chat_ids, project_id)
        self.set_queue(uid, project_id, 0, None)
        if not self.listening(uid):
            return
        self._projects.get(uid, {}).pop(project_id, None)
        self.publish(uid, {"type": "project", "project": project_id, **_no_pauses()})

    # --- the hub's listeners ---------------------------------------------

    def on_start(self, generation: Generation) -> None:
        if generation.uid is None:
            return
        self.publish(
            generation.uid,
            {
                "type": "turn_started",
                "project": generation.project_id,
                "chat": generation.conversation_id,
                "generation_id": generation.id,
                "origin": generation.origin,
                "kind": generation.kind,
                **_holder_fields(generation),
                "since": generation.started_at.isoformat(),
                "send_id": generation.send_id,
            },
        )

    def on_idle(self, generation: Generation) -> None:
        if generation.uid is None:
            return
        self.publish(
            generation.uid,
            {
                "type": "turn_ended",
                "project": generation.project_id,
                "chat": generation.conversation_id,
                "generation_id": generation.id,
                "origin": generation.origin,
                "kind": generation.kind,
                **_outcome(generation),
            },
        )
        self.refresh(
            generation.uid, project_id=generation.project_id, chats=[generation.conversation_id]
        )


def _idle_chat(project_id: str | None) -> dict[str, Any]:
    return {
        "project": project_id,
        "busy": None,
        "generation_id": None,
        "kind": None,
        "for": None,
        "work": None,
        "since": None,
    }


_closing: set[asyncio.Task[None]] = set()


async def _open(data_dir: Path) -> aiosqlite.Connection:
    """``connect``, except that a caller cancelled while it opens (a tab
    closed then) leaves no connection behind: it is closed on arrival."""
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


async def _project_mode_on(data_dir: Path) -> bool:
    conn = await _open(data_dir)
    try:
        return await modes.project_on(conn)
    finally:
        await conn.close()


feed = Feed()
hub.listen(on_start=feed.on_start, on_idle=feed.on_idle)
