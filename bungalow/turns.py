"""Turns: the row that starts one (the user's message, or an automatic
turn's empty start row, ``origin`` ``auto``) plus every row its generation
writes — step rows (assistant rows carrying
``tool_calls``), their tool rows and the final answer — each carrying the
starting row's id as ``turn_id``, the starting row included. A turn the
change limit ended has no answer: it ends on tool rows, the last of them
carrying ``turn_end``, and is as finished as any other. Deleting the
starting row takes the whole turn (``turn_id`` references ``messages(id)``
ON DELETE CASCADE); rows the migration couldn't place (before any user row)
keep NULL and are handled by position.

``return_turn`` takes a turn back out and hands its text to the
composer's server-synced draft — for a failed or stopped send, Undo and the
sweep of unfinished turns alike (``return_to_draft`` is it with the start
row's text); an automatic turn has no draft and never touches one — and
takes the turn's file changes back with it (``filestore.revert_turn``),
and its mail: what it sent that nothing carried yet is withdrawn, and what
it carried waits again (``bungalow.mail``). The pictures a tool showed are
attachment rows on its tool row (``attachments.origin`` = ``tool``): every
delete of messages removes them first, in the same transaction
(``drop_tool_pictures``) — a message's delete would otherwise leave them
unsent, indistinguishable by their link from the person's own uploads."""

import asyncio
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from bungalow import attachments, codec, filestore, keyring, mail
from bungalow.log import logger

# What happens to the mail a taken-back turn carried: ``returned`` (the
# user's own taking back, or a user turn's end: it waits for the user) or
# ``requeue`` (an automatic turn's end: it waits to be dispatched again).
RETURNED, REQUEUE = "returned", "requeue"
AUTO = "auto"
Settle = Callable[[aiosqlite.Connection], Awaitable[object]]


@dataclass(frozen=True, slots=True)
class PendingEnd:
    """An automatic turn whose rollback failed: its chat, and what its end
    still has to do once the turn is taken back (``settle``: the give-up or
    the pause its end meant; None: its mail simply waits again)."""

    conversation_id: str
    settle: Settle | None


# By start row id, in this process's memory: the sweep or the Undo that
# takes such a turn back applies its end. A restart pauses what waits and
# takes every leftover back at startup instead.
_pending_ends: dict[str, PendingEnd] = {}


def hold_end(turn_id: str, conversation_id: str, settle: Settle | None) -> None:
    _pending_ends[turn_id] = PendingEnd(conversation_id, settle)


def pending_end(turn_id: str) -> PendingEnd | None:
    return _pending_ends.get(turn_id)


def end_applied(turn_id: str) -> None:
    _pending_ends.pop(turn_id, None)


def drop_ends(conversation_ids: Iterable[str]) -> None:
    """The chats are deleted: their leftovers went with them."""
    gone = set(conversation_ids)
    for turn_id, end in list(_pending_ends.items()):
        if end.conversation_id in gone:
            del _pending_ends[turn_id]


def _pending_in(conversation_id: str) -> list[str]:
    return [t for t, end in _pending_ends.items() if end.conversation_id == conversation_id]


def _field(row: Mapping[str, Any], key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def starts_turn(row: Mapping[str, Any]) -> bool:
    """A row starts a turn when it is its own turn — or, for a row the
    migration couldn't place, when it is a user row."""
    turn_id = _field(row, "turn_id")
    if turn_id is not None:
        return bool(turn_id == row["id"])
    return row["role"] == "user"


def last_turn(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The last turn of ``rows`` (in conversation order): the last row that
    starts one and every row after it; empty when none starts one."""
    for index in range(len(rows) - 1, -1, -1):
        if starts_turn(rows[index]):
            return list(rows[index:])
    return []


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def drop_tool_pictures(
    conn: aiosqlite.Connection, message_ids: Sequence[str]
) -> set[str]:
    """Delete the tool pictures linked to ``message_ids`` — before those
    messages are deleted, in the caller's transaction — and return their
    owners, whose versions the caller releases in the same transaction."""
    if not message_ids:
        return set()
    placeholders = ",".join("?" * len(message_ids))
    cursor = await conn.execute(
        "SELECT DISTINCT user_uid FROM attachments"
        f" WHERE origin = ? AND message_id IN ({placeholders})",
        (attachments.TOOL_ORIGIN, *message_ids),
    )
    owners = {row["user_uid"] for row in await cursor.fetchall()}
    if owners:
        await conn.execute(
            f"DELETE FROM attachments WHERE origin = ? AND message_id IN ({placeholders})",
            (attachments.TOOL_ORIGIN, *message_ids),
        )
    return owners


@dataclass(slots=True)
class MailBack:
    """What taking a turn back did to its mail: the ids it had sent that
    were withdrawn, and those it had carried that wait again."""

    withdrawn: list[str]
    returned: list[str]

    def __bool__(self) -> bool:
        return bool(self.withdrawn or self.returned)


class Returned(list[dict[str, str]]):
    """``return_turn``'s answer: the dropped top-level rows ``[{id,
    filename, why}]`` — the list itself, as callers have always read it —
    ``files``, the turn's file revert (``filestore.RevertReport``), None
    when it names nothing, ``mail`` (``MailBack``), None likewise, and
    ``draft``, the conversation's draft as stored once the rollback's merge
    wrote it (read in its transaction; None when it holds none, or for an
    automatic turn's, which never touches it)."""

    def __init__(
        self,
        dropped: Iterable[dict[str, str]] = (),
        files: filestore.RevertReport | None = None,
        mail: MailBack | None = None,
        draft: str | None = None,
    ) -> None:
        super().__init__(dropped)
        self.files = files
        self.mail = mail
        self.draft = draft

    @property
    def dropped(self) -> list[dict[str, str]]:
        return list(self)


_WS = " \t\r\n"


def _own_autosave(text: str, content: str, seen: str | None) -> bool:
    return text == seen or content.startswith(text.strip(_WS))


def unclaimed_draft(
    stored: str | None,
    content: str,
    *,
    seen: str | None = None,
    swept: str | None = None,
    claim: bool = True,
) -> str | None:
    """What of the stored draft a send of ``content`` leaves in place. None
    when it is the send's own autosave: NULL, equal to ``seen`` (the
    client's last-saved draft, ``draft_seen``), or a trimmed prefix of the
    text. ``swept`` alone when the send's pre-flight sweep put that text
    back on top of such an autosave (``swept + "\n" + autosave``, the
    rollback's merge). Otherwise all of it: another device's draft, or text
    a sweep put back. ``claim`` False (a Regenerate's re-send, whose text was
    never typed): never the send's own, only an empty one counts as none."""
    if stored is None or (not claim and not stored.strip(_WS)):
        return None
    if not claim:
        return stored
    if _own_autosave(stored, content, seen):
        return None
    if (
        swept
        and stored.startswith(swept + "\n")
        and _own_autosave(stored[len(swept) + 1 :], content, seen)
    ):
        return swept
    return stored


async def return_to_draft(
    conn: aiosqlite.Connection,
    conversation_id: str,
    user_message_id: str | None,
    content: str,
    *,
    data_dir: Path | None = None,
    release: Iterable[str] = (),
    reason: str = "returned",
    seen: str | None = None,
    swept: str | None = None,
    claim: bool = True,
) -> Returned:
    """``return_turn`` with the start row's text as the draft. ``seen``,
    ``swept`` and ``claim`` decide, when the start row was never persisted,
    which stored draft is the send's own autosave (``unclaimed_draft``)."""
    return await return_turn(
        conn,
        conversation_id,
        user_message_id,
        draft=content,
        reason=reason,
        data_dir=data_dir,
        release=release,
        seen=seen,
        swept=swept,
        claim=claim,
    )


def _whole_lines(stored: str, content: str) -> int:
    """Where ``content`` stands in a draft as whole lines, or -1."""
    return f"\n{stored}\n".find(f"\n{content}\n")


def holds_text(stored: str | None, content: str) -> bool:
    """Whether a message put back into the draft is still there: on top of
    it, or under what an Undo put back since."""
    return stored is not None and _whole_lines(stored, content) >= 0


def without_text(stored: str | None, content: str) -> str | None:
    """The draft as it was before ``content`` was put back into it; as it is
    when it no longer holds it (another device's, or edited since). Of two
    such lines the first goes: the one put back is on top."""
    if stored is None or stored == content:
        return None
    at = _whole_lines(stored, content)
    if at < 0:
        return stored
    before, after = stored[: max(0, at - 1)], stored[at + len(content) + 1 :]
    return "\n".join(part for part in (before, after) if part) or None


async def return_turn(
    conn: aiosqlite.Connection,
    conversation_id: str,
    turn_id: str | None,
    *,
    draft: str | None,
    reason: str,
    carried: str = RETURNED,
    data_dir: Path | None = None,
    release: Iterable[str] = (),
    settle: Settle | None = None,
    seen: str | None = None,
    swept: str | None = None,
    claim: bool = True,
) -> Returned:
    """THE rollback: take a turn back out of the conversation — its file
    changes, its mail, its starting row and every row of it — and hand
    ``draft`` to the server-synced draft (None, an automatic turn's: the
    draft is never touched), in one transaction: the caller's, or a ``BEGIN
    IMMEDIATE`` taken here (and rolled back here on a failure), committed
    here either way. ``reason`` is the end's code (``stopped``, ``undone``,
    ``swept``, a failure's), recorded on the mail it withdraws; ``carried``
    what becomes of the mail it carried (``RETURNED`` or ``REQUEUE``), and
    ``settle`` what else the end does, in the same transaction once that
    mail waits again (an automatic turn's give-up, a pause, a take-back).

    The file changes go first (``filestore.revert_turn``, keyed on the
    turn's plain id, idempotent): what the turn wrote is put back, or
    deleted when the turn created it; the blobs that frees are unlinked
    after the commit with the rest. Its mail next, keyed on the start row's
    id before that row goes (its delete clears the carried pieces' link):
    what the turn sent and nothing carried yet is withdrawn
    (``mail.withdraw_sent``) — every piece it sent while running is still
    ``pending``, as a turn's mail waits for its landing — and what it
    carried goes back to wait for the chat's next turn
    (``mail.return_carried``). The pictures its tool rows showed are
    deleted next (``drop_tool_pictures``), never returned; their owners'
    versions are released with ``release``'s (the owners of pictures a
    caller already dropped: Undo deletes its rows by id before calling
    this). The starting row's DELETE SET NULLs its attachment links
    (migration 004), which is what makes the uploads re-sendable. A
    returned row made from a project file whose version was hidden or
    detached meanwhile is dropped instead — no unsent row may reference
    such a version (the release rules count sent rows alone) — with the
    space it held released in the same transaction; the released blobs are
    unlinked after the commit when ``data_dir`` is given (else the janitor
    removes them). The dropped top-level rows come back as ``[{id,
    filename, why}]``, ``why`` ``file_deleted`` (the file, or a folder above
    it, is gone) or ``version_deleted`` (only that version); the revert
    rides as ``files``.

    The draft merge: a send clears the draft only when it is its own
    autosave (``unclaimed_draft``), so a non-NULL stored draft is a NEWER
    concurrent save (another device typing mid-flight) or text a sweep put
    back — prepend instead of overwriting it, the same merge the client applies
    locally; equal content (a pre-commit failure with the autosave still
    stored) plain-writes, never duplicates; empty content (an
    attachment-only send) leaves the stored draft as it is. The unlinked
    uploads get a fresh ``created_at``: the orphan janitor's 24 h count from
    the upload otherwise — an exchange undone a week later would lose its
    files at the next sweep with the chips still in the composer.
    ``user_message_id`` is None when nothing was persisted — a send
    cancelled while queued at the gate, or stopped in its pre-flight — and
    only the draft is written. When the user row was never persisted (None,
    or rolled back before its commit) the send never cleared the draft
    either: what is stored is usually this send's own pre-send autosave,
    debounced and often a stale prefix of the text, so what
    ``unclaimed_draft`` calls the send's own (with ``seen`` and ``swept``)
    is overwritten; anything else is merged."""
    if carried not in (RETURNED, REQUEUE):
        raise ValueError(f"carried mail can't be {carried!r}")
    began = not conn.in_transaction
    if began:
        await conn.execute("BEGIN IMMEDIATE")
    try:
        dropped, released, files, back, stored = await _return_rows(
            conn,
            conversation_id,
            turn_id,
            draft,
            set(release),
            reason,
            carried,
            settle,
            seen=seen,
            swept=swept,
            claim=claim,
        )
        await conn.commit()
    except BaseException:
        if began:
            await conn.rollback()
        raise
    if released and data_dir is not None:
        await asyncio.to_thread(filestore.unlink_blobs, data_dir, released)
    return Returned(dropped, files, back, stored)


async def _return_rows(
    conn: aiosqlite.Connection,
    conversation_id: str,
    user_message_id: str | None,
    content: str | None,
    releasing: set[str],
    reason: str,
    carried: str = RETURNED,
    settle: Settle | None = None,
    *,
    seen: str | None = None,
    swept: str | None = None,
    claim: bool = True,
) -> tuple[
    list[dict[str, str]], list[str], filestore.RevertReport | None, MailBack | None, str | None
]:
    returned: list[str] = []
    persisted = False
    released: list[str] = []
    files: filestore.RevertReport | None = None
    back: MailBack | None = None
    if user_message_id is not None:
        cursor = await conn.execute(
            "SELECT user_uid FROM conversations WHERE id = ?", (conversation_id,)
        )
        owner = await cursor.fetchone()
        if owner is not None:
            report = await filestore.revert_turn(
                conn, owner["user_uid"], conversation_id, user_message_id, _now()
            )
            released.extend(report.released)
            files = report or None
        withdrawn = await mail.withdraw_sent(
            conn, conversation_id, [user_message_id], reason=reason
        )
        back = MailBack(
            withdrawn,
            await mail.return_carried(
                conn, [user_message_id], withdrawn=withdrawn, returned=carried == RETURNED
            ),
        )
        back = back or None
    if settle is not None:
        # While the start row still links what it carried.
        await settle(conn)
    if user_message_id is not None:
        cursor = await conn.execute(
            "SELECT id FROM messages WHERE conversation_id = ? AND (turn_id = ? OR id = ?)",
            (conversation_id, user_message_id, user_message_id),
        )
        releasing |= await drop_tool_pictures(conn, [row["id"] for row in await cursor.fetchall()])
        cursor = await conn.execute(
            "SELECT id FROM attachments WHERE message_id = ? AND origin IS NULL",
            (user_message_id,),
        )
        returned = [row["id"] for row in await cursor.fetchall()]
        await conn.execute(
            "DELETE FROM messages WHERE conversation_id = ? AND turn_id = ? AND id <> ?",
            (conversation_id, user_message_id, user_message_id),
        )
        cursor = await conn.execute("DELETE FROM messages WHERE id = ?", (user_message_id,))
        persisted = cursor.rowcount > 0
    dropped: list[dict[str, str]] = []
    if returned:
        placeholders = ",".join("?" * len(returned))
        await conn.execute(
            f"UPDATE attachments SET created_at = ? WHERE id IN ({placeholders})",
            (_now(), *returned),
        )
        cursor = await conn.execute(
            "SELECT a.id, a.filename, a.source_id, a.user_uid, v.entry_id FROM attachments a"
            " JOIN project_file_versions v ON v.owner_uid = a.user_uid AND v.id = a.version_id"
            f" WHERE a.message_id IS NULL AND a.id IN ({placeholders})"
            " AND (v.entry_id IS NULL OR v.hidden_at IS NOT NULL)",
            tuple(returned),
        )
        gone = await cursor.fetchall()
        if gone:
            ids = [row["id"] for row in gone]
            await conn.execute(
                f"DELETE FROM attachments WHERE id IN ({','.join('?' * len(ids))})", ids
            )
            releasing |= {row["user_uid"] for row in gone}
            dropped = [
                {
                    "id": row["id"],
                    "filename": row["filename"],
                    "why": "file_deleted" if row["entry_id"] is None else "version_deleted",
                }
                for row in gone
                if row["source_id"] is None
            ]
    for uid in sorted(releasing):
        released.extend(await filestore.release_versions(conn, uid))
    if content is None:
        pass  # an automatic turn: no draft, never merged into another's
    elif persisted:
        if content:
            cursor = await conn.execute(
                "SELECT draft FROM conversations WHERE id = ?", (conversation_id,)
            )
            row = await cursor.fetchone()
            if row is not None:
                draft = row["draft"]
                merged = content if draft is None or draft == content else f"{content}\n{draft}"
                await conn.execute(
                    "UPDATE conversations SET draft = ? WHERE id = ?",
                    (await codec.seal_for(conn, conversation_id, merged), conversation_id),
                )
    elif content:
        # What looks like this send's own autosave is overwritten
        # (``unclaimed_draft``); anything else may be newer — another device
        # typing during a gate wait — and is merged: a merge at worst
        # duplicates, an overwrite would lose text. Read and written under
        # this transaction's write lock.
        cursor = await conn.execute(
            "SELECT draft FROM conversations WHERE id = ?", (conversation_id,)
        )
        row = await cursor.fetchone()
        if row is not None:
            if not claim and holds_text(row["draft"], content):
                merged = row["draft"]
            else:
                left = unclaimed_draft(row["draft"], content, seen=seen, swept=swept, claim=claim)
                merged = content if left is None or left == content else f"{content}\n{left}"
            await conn.execute(
                "UPDATE conversations SET draft = ? WHERE id = ?",
                (await codec.seal_for(conn, conversation_id, merged), conversation_id),
            )
    stored: str | None = None
    if content is not None:
        cursor = await conn.execute(
            "SELECT draft FROM conversations WHERE id = ?", (conversation_id,)
        )
        row = await cursor.fetchone()
        stored = row["draft"] if row is not None else None
    return dropped, released, files, back, stored


# The conversations whose last row is a step or a tool row: a turn that was
# never finished (a hard kill, or a rollback whose own cleanup failed) —
# unless that row says how the turn ended (``turn_end``: the change limit
# ended it and kept it). ``{lone}``: an automatic turn's start row alone
# (killed before its first step, or mid-answer, or a rollback that failed)
# — asked only where no live turn can own it.
_UNFINISHED = (
    "SELECT m.conversation_id, m.turn_id FROM messages m"
    " WHERE (((m.role = 'tool' OR (m.role = 'assistant' AND m.tool_calls IS NOT NULL))"
    " AND m.turn_end IS NULL){lone}) {scope}"
    " AND m.rowid = (SELECT m2.rowid FROM messages m2 WHERE m2.conversation_id = m.conversation_id"
    " ORDER BY m2.created_at DESC, m2.rowid DESC LIMIT 1)"
)
_LONE_AUTO = " OR (m.role = 'user' AND m.origin = 'auto'{only})"


async def unfinished_turns(
    conn: aiosqlite.Connection,
    conversation_ids: Sequence[str] | None = None,
    *,
    lone_auto: bool | Collection[str] = False,
) -> list[tuple[str, str]]:
    """``(conversation id, turn id)`` of every turn never finished — of
    ``conversation_ids``, or of all conversations; ``lone_auto`` adds an
    automatic turn's lone start row (True: any — at startup, when nothing
    runs, or where the caller asks with the write lock held that nothing
    does; a collection: those turn ids only). A row the migration couldn't
    place (no turn id) is left out."""
    lone, only = "", ()
    if lone_auto is True:
        lone = _LONE_AUTO.format(only="")
    elif lone_auto:
        only = tuple(lone_auto)
        lone = _LONE_AUTO.format(only=f" AND m.turn_id IN ({','.join('?' * len(only))})")
    if conversation_ids is None:
        sql, params = _UNFINISHED.format(scope="", lone=lone), only
    elif not conversation_ids:
        return []
    else:
        marks = ",".join("?" * len(conversation_ids))
        sql = _UNFINISHED.format(scope=f"AND m.conversation_id IN ({marks})", lone=lone)
        params = (*only, *conversation_ids)
    cursor = await conn.execute(sql, params)
    return [
        (row["conversation_id"], row["turn_id"])
        for row in await cursor.fetchall()
        if row["turn_id"] is not None
    ]


# The ``earlier_reply_undone`` notice when only the text came back.
EARLIER_TEXT_BACK = "Your earlier unfinished message was put back in the composer."


@dataclass(slots=True)
class Swept:
    """``sweep_unfinished``'s answer: the turns taken back, their file
    reverts together (None when they name nothing), and the stranded mail
    sent back to wait (``mail.sweep_stranded``); ``text``: whether a user
    turn's text came back to the draft, and ``draft_text`` that text (the
    head of the merged draft); ``withdrawn``: the unsent mail of a turn
    that is gone, withdrawn (``mail.withdraw_orphaned``)."""

    count: int = 0
    files: filestore.RevertReport | None = None
    mail: int = 0
    text: bool = False
    withdrawn: int = 0
    draft_text: str | None = None


async def sweep_unfinished(
    conn: aiosqlite.Connection,
    data_dir: Path | None,
    conversation_id: str | None = None,
    *,
    running: mail.Running = (),
    lone_auto: bool = False,
) -> Swept:
    """Take every unfinished turn — of one conversation, or of all — back to
    its conversation's draft, as the drain would have (``return_to_draft``:
    its file changes are reverted, and a returned row on a hidden or
    detached version is dropped); an automatic turn has no draft: what it
    carried waits to be dispatched again (``REQUEUE``), and its end is
    applied with it when its rollback failed in this process
    (``PendingEnd``: the give-up or pause it meant); at startup its chain
    pauses with every other (``mail.pause_waiting``). Nothing is generated.
    At startup (``conversation_id`` None) nothing is in flight; the
    pre-flights of a send, a compaction and an automatic turn call it for
    their conversation when nothing is, with ``running`` — the chats
    generating now, asked after the read — so a turn another request
    started meanwhile is left alone. ``conn`` holds no transaction: each
    turn goes back in its own ``BEGIN IMMEDIATE``. A lone user row with no
    steps is left as it is (it wrote nothing: writes commit with a step); a
    lone automatic start row is taken back at startup, by the scheduler's
    tick (``lone_auto``, with ``running`` naming every chat a generation or
    pre-flight holds, asked again with the write lock held: a start row is
    written only by a generation already registered), and by any sweep when
    its end is pending here. Then the belt for mail
    (``mail.sweep_stranded``, the same ``running``, which logs a warning
    count: no path should leave one): a piece still ``delivered`` whose
    carrying row is gone or whose carrying turn landed goes back to wait;
    at startup, one a start row a kill left carries is ``read``, the row
    staying in the history. For one conversation with nothing live there,
    its ``pending`` mail whose sending turn is gone is withdrawn first
    (``mail.withdraw_orphaned``, startup's belt, scoped to the chat; the
    write lock taken only when a read finds some). Across
    all conversations one turn that fails is
    logged by type and left for its chat's next pre-flight sweep, and the
    rest still go back; for one conversation the failure is raised. Logs ids
    and counts only."""
    swept = Swept()
    live = running if callable(running) else set(running).__contains__
    startup = conversation_id is None
    pending = [] if startup or lone_auto else _pending_in(conversation_id or "")
    lone: dict[str, bool | list[str]] = (
        {"lone_auto": True} if startup or lone_auto else {"lone_auto": pending} if pending else {}
    )
    locked: list[str] = []
    for chat, turn_id in await unfinished_turns(
        conn, None if startup else [conversation_id], **lone
    ):
        project_id = await codec.project_of(conn, chat)
        if codec.is_encrypted(project_id) and not keyring.has_key(project_id or ""):
            locked.append(chat)
            continue
        cursor = await conn.execute(
            "SELECT content, origin FROM messages WHERE id = ? AND conversation_id = ?",
            (turn_id, chat),
        )
        start = await cursor.fetchone()
        if start is None:
            continue
        automatic = start["origin"] == AUTO
        end = _pending_ends.get(turn_id) if automatic else None
        try:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                # Asked again with the write lock held: a turn a generation
                # started or finished since the read is left alone.
                if live(chat) or (chat, turn_id) not in await unfinished_turns(
                    conn, [chat], **lone
                ):
                    await conn.rollback()
                    continue
                returned = await return_turn(
                    conn,
                    chat,
                    turn_id,
                    draft=None if automatic else start["content"],
                    reason="swept",
                    carried=REQUEUE if automatic else RETURNED,
                    data_dir=data_dir,
                    settle=end.settle if end is not None else None,
                )
            except BaseException:
                if conn.in_transaction:
                    await conn.rollback()
                raise
        except Exception as exc:
            if conversation_id is not None:
                raise
            logger.error(
                "unfinished turn not swept conversation=%s turn=%s: %s",
                chat,
                turn_id,
                type(exc).__name__,
            )
            continue
        swept.count += 1
        if not automatic and start["content"]:
            swept.text = True
            swept.draft_text = start["content"]
        if end is not None:
            end_applied(turn_id)
        if returned.files:
            if swept.files is None:
                swept.files = filestore.RevertReport()
            swept.files.add(returned.files)
    if swept.count:
        logger.info("unfinished turns swept back to their drafts: %d", swept.count)
    if locked:
        logger.info(
            "unfinished turns left for their project's unlock: %d chats=%s",
            len(locked),
            ",".join(sorted(set(locked))),
        )
    if (
        conversation_id is not None
        and not live(conversation_id)
        and await mail.has_orphaned(conn, sender_id=conversation_id)
    ):
        # The write lock only when the read finds some: a send's pre-flight
        # otherwise takes none here.
        await conn.execute("BEGIN IMMEDIATE")
        try:
            if not live(conversation_id):
                withdrawn = await mail.withdraw_orphaned(conn, sender_id=conversation_id)
                swept.withdrawn = len(withdrawn)
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        if swept.withdrawn:
            logger.warning(
                "unsent mail of a gone turn withdrawn conversation=%s count=%d",
                conversation_id,
                swept.withdrawn,
            )
    try:
        swept.mail = await mail.sweep_stranded(conn, conversation_id, running=running)
    except Exception as exc:
        if conversation_id is not None:
            raise
        logger.error("stranded mail not swept: %s", type(exc).__name__)
    return swept
