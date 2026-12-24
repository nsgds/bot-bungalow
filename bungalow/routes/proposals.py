"""Proposals: a write kept instead of made, in a reply whose chat holds
another chat's words (``tools.relayed_result``) — what it would make of the
file as it is now, and the owner applying it, one at a time or a reply's
all in order.

Applying re-runs the call with the owner's authority through the write
tool's own runner (``tools.run_call``: the path, size, encoding and folder
rules, the disk floor) and stores it through the step commit's own belt
(``turnrun.store_applied``: the quota, the version caps) under ``BEGIN
IMMEDIATE``: the version keeps its reply's turn and tool row, so the reply's
Undo takes it back, is marked applied (``applied_from_message_id``: it never
marks the Files tab) and counts toward no change limit. ``edit_file``
applies to the current text and is refused when its ``old_text`` no longer
matches once; ``write_file`` over a file changed since the proposal asks
first (``confirm_changed``) — changed: a newer version, another file at
its path than when it was proposed, or none where one was; ``append_file`` appends to the current
text, and asks first only when its file is gone from its path (it would make
a new file holding only what it appends). A proposal applies at most once,
and only once its reply has landed.

Owner-scoped like every conversation route — another user's chat is the
same 404 as a missing one — then refused while Project Mode is off
(``usable_conversation``). Logs carry ids only."""

import asyncio
import json
from dataclasses import dataclass
from typing import Any

import aiosqlite
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, StrictBool

from bungalow import blobcrypt, filestore, limits, mail, tools, turnrun
from bungalow.db import DbConnection
from bungalow.feed import feed
from bungalow.identity import CurrentUser
from bungalow.log import logger
from bungalow.routes.conversations import _tool_changes, usable_conversation
from bungalow.turnrun import _now, _release_placed, _stored_calls
from bungalow.upstream import StepCall

router = APIRouter(prefix="/api")

# What run_call may take of the change budget for one apply: more than any
# write takes (the file and a folder for each level), so it never runs out.
_APPLY_CHANGES = filestore.PATH_SEGMENTS_MAX + 1
# A write whose file changed between its run and its store runs again, at
# most this many times in all.
_ATTEMPTS = 3
# A preview's refusal as ``why_not``.
_WHY_NOT = {
    "no_match": "edit_no_match",
    "ambiguous": "edit_no_match",
    "not_text": "not_text",
    "gone": "gone",
    "not_found": "gone",
    "no_change": "no_change",
    "too_large": "too_large",
    "path": "path",
    "is_folder": "path",
}
# ``why_not``'s order, when more than one holds.
_FIRST = (
    "applied",
    "turn_running",
    "bad_arguments",
    "gone",
    "not_text",
    "path",
    "too_large",
    "edit_no_match",
    "no_change",
)


class ApplyIn(BaseModel):
    """``confirm_changed``: apply a write_file over a file changed since
    its proposal."""

    model_config = ConfigDict(extra="forbid")

    confirm_changed: StrictBool = False


@dataclass(frozen=True)
class _Proposal:
    """A proposal as stored: its tool row (id, turn, time, tool), the path
    as its call named it, why it was kept, the file the path named then,
    the call itself (None when it can't be read back) and the version it
    made once applied (``{version_id, number}``)."""

    id: str
    turn_id: str
    created_at: str
    tool: str
    tool_call_id: str
    path: str
    reason: str
    file_id: str | None
    call: StepCall | None
    applied: dict[str, Any] | None


class _Stop(Exception):
    """A proposal that can't apply: the status, the error code, the
    refusal's own words when it has them, and for ``changed_since`` whether
    nothing is at its path now (``gone``)."""

    def __init__(
        self, status: int, error: str, message: str | None = None, *, gone: bool = False
    ) -> None:
        super().__init__(error)
        self.status = status
        self.error = error
        self.message = message
        self.gone = gone

    def http(self) -> HTTPException:
        detail: dict[str, Any] = {"error": self.error}
        if self.message:
            detail["message"] = self.message
        if self.gone:
            detail["gone"] = True
        return HTTPException(status_code=self.status, detail=detail)


def _changed(file_id: str | None) -> _Stop:
    """A file changed since its proposal: ``gone`` when no file
    is at its path now (the one it was proposed against renamed, moved or
    deleted)."""
    return _Stop(409, "changed_since", gone=file_id is None)


async def _asks_over(
    db: aiosqlite.Connection, tool: str, file_id: str | None, proposal: _Proposal
) -> bool:
    """Whether applying asks first: a write_file over a file changed since
    its proposal, an append_file whose file is gone from its path."""
    if tool == tools.APPEND_FILE:
        return file_id is None and proposal.file_id is not None
    return await _changed_since(db, file_id, proposal)


def _step_call(entry: dict[str, Any]) -> StepCall | None:
    """A stored call as run_call takes it, when it is a write a proposal
    can be kept of (``tools.proposable``)."""
    raw = entry.get("arguments") or ""
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    name, call_id = str(entry.get("name") or ""), str(entry.get("id") or "")
    call = StepCall(0, call_id, name, raw, None, parsed, False)
    return call if tools.proposable(call) is not None else None


async def _proposals(
    db: aiosqlite.Connection,
    uid: str,
    conversation_id: str,
    *,
    proposal_id: str | None = None,
    turn_id: str | None = None,
) -> list[_Proposal]:
    """One proposal (``proposal_id``) or a reply's every one (``turn_id``)
    of the owner's chat, in the order their calls were made."""
    where = "p.message_id = ?" if proposal_id is not None else "m.turn_id = ?"
    async with db.execute(
        "SELECT m.id, m.turn_id, m.created_at, m.tool_name, m.tool_call_id, p.path, p.reason,"
        " p.file_id, p.applied_version_id, p.applied_number FROM file_proposals p"
        " JOIN messages m ON m.id = p.message_id"
        f" WHERE p.owner_uid = ? AND m.conversation_id = ? AND {where}"
        " ORDER BY m.created_at, m.rowid",
        (uid, conversation_id, proposal_id if proposal_id is not None else turn_id),
    ) as cursor:
        rows = await cursor.fetchall()
    if not rows:
        return []
    turns = sorted({row["turn_id"] for row in rows})
    async with db.execute(
        "SELECT turn_id, tool_calls FROM messages WHERE conversation_id = ?"
        f" AND turn_id IN ({','.join('?' * len(turns))}) AND role = 'assistant'"
        " AND tool_calls IS NOT NULL",
        (conversation_id, *turns),
    ) as cursor:
        steps = await cursor.fetchall()
    calls = {
        (step["turn_id"], entry.get("id")): entry
        for step in steps
        for entry in _stored_calls(step["tool_calls"]) or []
    }
    out: list[_Proposal] = []
    for row in rows:
        entry = calls.get((row["turn_id"], row["tool_call_id"]))
        applied = row["applied_version_id"]
        out.append(
            _Proposal(
                id=row["id"],
                turn_id=row["turn_id"],
                created_at=row["created_at"],
                tool=row["tool_name"],
                tool_call_id=row["tool_call_id"],
                path=row["path"],
                reason=row["reason"],
                file_id=row["file_id"],
                call=_step_call(entry) if entry is not None else None,
                applied=(
                    {"version_id": applied, "number": row["applied_number"]} if applied else None
                ),
            )
        )
    return out


async def _one(
    db: aiosqlite.Connection, uid: str, conversation_id: str, proposal_id: str
) -> _Proposal:
    found = await _proposals(db, uid, conversation_id, proposal_id=proposal_id)
    if not found:
        raise HTTPException(status_code=404, detail="proposal not found")
    return found[0]


async def _context(
    request: Request, db: aiosqlite.Connection, uid: str, conversation: aiosqlite.Row, turn_id: str
) -> tools.ToolContext:
    """What the write runner reaches for the owner: their project and quota,
    the disk floor, the reply's turn (a version records it)."""
    caps = await limits.in_force(db, request.app.state.settings)
    return tools.ToolContext(
        db,
        request.app.state.settings.data_dir,
        conversation["project_id"],
        uid,
        False,
        app=request.app,
        min_free_bytes=caps["min_free_disk_mb"] * limits.MIB,
        writes=True,
        conversation_id=conversation["id"],
        turn_id=turn_id,
        quota=caps["project_quota_mb"] * limits.MIB,
        live=request.app.state.store_live,
        changes_max=_APPLY_CHANGES,
    )


async def _text(
    ctx: tools.ToolContext, version: dict[str, Any] | aiosqlite.Row
) -> tuple[str, bool]:
    """A text version's text, as the text preview reads it (its first
    ``filestore.TEXT_PREVIEW_MAX_BYTES``), and whether that clipped it;
    empty when it can't be read."""
    path = filestore.blob_path(ctx.data_dir, version["blob_id"])
    try:
        return await asyncio.to_thread(
            filestore.read_text_preview, path, version["text_encoding"], ctx.project_id
        )
    except (OSError, UnicodeDecodeError, KeyError, blobcrypt.DamagedFile):
        return "", False


async def _current(
    ctx: tools.ToolContext, raw: object
) -> tuple[str | None, dict[str, Any] | None, bool]:
    """The file the path names now: its id, ``{version_id, number, text,
    truncated, size}`` of its latest version (None: no such file) and
    whether it is no longer text (its ``text`` then empty)."""
    target = await filestore.resolve_for_write(ctx.db, ctx.project_id, ctx.uid, raw)
    if not isinstance(target, filestore.WriteTarget) or target.latest is None:
        entry_id = target.entry_id if isinstance(target, filestore.WriteTarget) else None
        return entry_id, None, False
    latest = target.latest
    version = {
        "version_id": latest["id"],
        "number": latest["number"],
        "size": int(latest["size"] or 0),
    }
    if latest["reader"] != "text":
        return target.entry_id, {**version, "text": "", "truncated": False}, True
    text, truncated = await _text(ctx, latest)
    return target.entry_id, {**version, "text": text, "truncated": truncated}, False


async def _changed_since(
    db: aiosqlite.Connection, file_id: str | None, proposal: _Proposal
) -> bool:
    """Whether the file the path names now (``file_id``) is another than
    when the proposal was made — renamed, moved or made there since, unless
    its own reply's applied proposal made it, or none now where one was
    (renamed, moved or deleted since) — or has a visible version newer than
    the proposal, its own reply's applied proposals aside."""
    if file_id is None:
        return proposal.file_id is not None
    if file_id != proposal.file_id:
        async with db.execute(
            "SELECT created_turn_id FROM project_entries WHERE id = ?", (file_id,)
        ) as cursor:
            row = await cursor.fetchone()
        if row is None or row["created_turn_id"] != proposal.turn_id:
            return True
    async with db.execute(
        "SELECT 1 FROM project_file_versions WHERE entry_id = ? AND hidden_at IS NULL"
        " AND created_at > ? AND NOT (turn_id IS ? AND applied_from_message_id IS NOT NULL)"
        " LIMIT 1",
        (file_id, proposal.created_at, proposal.turn_id),
    ) as cursor:
        return await cursor.fetchone() is not None


async def _applied_text(ctx: tools.ToolContext, version_id: str) -> dict[str, str] | None:
    async with ctx.db.execute(
        "SELECT blob_id, text_encoding, reader FROM project_file_versions"
        " WHERE id = ? AND owner_uid = ?",
        (version_id, ctx.uid),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None or row["reader"] != "text":
        return None
    text, _ = await _text(ctx, row)
    return {"text": text}


async def _describe(
    request: Request,
    db: aiosqlite.Connection,
    uid: str,
    conversation: aiosqlite.Row,
    proposal: _Proposal,
) -> dict[str, Any]:
    """The GET shape: the file as it is now, what the proposal would make
    of it (once applied, what it made), and whether it may apply."""
    ctx = await _context(request, db, uid, conversation, proposal.turn_id)
    arguments = tools.proposable(proposal.call) if proposal.call is not None else None
    raw = arguments["path"] if arguments is not None else proposal.path
    file_id, current, not_text = await _current(ctx, raw)
    held: set[str] = set()
    proposed: dict[str, str] | None = None
    if proposal.applied is not None:
        held.add("applied")
        proposed = await _applied_text(ctx, proposal.applied["version_id"])
    elif arguments is not None:
        preview = await tools.preview_write(ctx, proposal.tool, arguments)
        if preview.written is not None:
            proposed = {"text": tools.written_text(preview.written)}
            if preview.written.noop:
                held.add("no_change")
        elif (why := _WHY_NOT.get(preview.outcome.removeprefix("error:"))) is not None:
            held.add(why)
    else:
        held.add("bad_arguments")
    if not_text:
        held.add("not_text")
    if not await mail.landed(db, proposal.turn_id):
        held.add("turn_running")
    why_not = next((why for why in _FIRST if why in held), None)
    return {
        "id": proposal.id,
        "path": proposal.path,
        "action": tools.PROPOSAL_ACTIONS[proposal.tool],
        "file_id": file_id,
        "reason": proposal.reason,
        "new_file": proposal.file_id is None,
        "current": current,
        "proposed": proposed,
        "applied": proposal.applied,
        "can_apply": why_not is None,
        "why_not": why_not,
        "changed_since": await _changed_since(db, file_id, proposal),
    }


def _refusal(result: tools.ToolResult) -> _Stop:
    """A write's refusal as the apply's: an edit whose old_text no longer
    matches once is 409 ``edit_no_match``, any other its own code, 422."""
    if result.ok:
        return _Stop(422, "no_change", result.summary)
    code = result.outcome.removeprefix("error:")
    if code in ("no_match", "ambiguous"):
        return _Stop(409, "edit_no_match", result.summary)
    return _Stop(422, code, result.summary)


async def _unapplied(db: aiosqlite.Connection, proposal: _Proposal) -> None:
    """Under the lock: the proposal is still there (its reply not taken
    back meanwhile: 404) and not applied."""
    async with db.execute(
        "SELECT applied_version_id FROM file_proposals WHERE message_id = ?", (proposal.id,)
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise _Stop(404, "taken_back")
    if row["applied_version_id"] is not None:
        raise _Stop(409, "applied")


async def _apply(
    request: Request,
    db: aiosqlite.Connection,
    uid: str,
    conversation: aiosqlite.Row,
    proposal: _Proposal,
    *,
    confirm_changed: bool,
) -> turnrun.Applied:
    """Apply one proposal (module docstring); ``_Stop`` when it can't."""
    async with db.execute(
        "SELECT copied_from FROM messages WHERE id = ?", (proposal.id,)
    ) as cursor:
        row = await cursor.fetchone()
    if row is not None and row["copied_from"] is not None:
        # A fork's copy is history: it applies, at most once, in its source.
        raise _Stop(409, "copied")
    if proposal.applied is not None:
        raise _Stop(409, "applied")
    if not await mail.landed(db, proposal.turn_id):
        raise _Stop(409, "turn_running")
    if proposal.call is None:
        raise _Stop(422, "bad_arguments")
    arguments = tools.proposable(proposal.call) or {}
    ctx = await _context(request, db, uid, conversation, proposal.turn_id)
    asks = proposal.tool in (tools.WRITE_FILE, tools.APPEND_FILE) and not confirm_changed
    for attempt in range(_ATTEMPTS):
        if asks:
            file_id = await turnrun.proposal_file(db, ctx.project_id, uid, arguments["path"])
            if await _asks_over(db, proposal.tool, file_id, proposal):
                raise _changed(file_id)
        step = tools.StepWrites(limit=_APPLY_CHANGES)
        try:
            result = await tools.run_call(ctx, proposal.call, writes=step)
            if result.written is None:
                raise _refusal(result)
            try:
                await db.execute("BEGIN IMMEDIATE")
            except aiosqlite.OperationalError:
                raise _Stop(503, "busy") from None
            try:
                await _unapplied(db, proposal)
                if asks and await _asks_over(
                    db, proposal.tool, result.written.entry_id, proposal
                ):
                    raise _changed(result.written.entry_id)
                stored = await turnrun.store_applied(
                    db, ctx, result.written, message_id=proposal.id
                )
                if isinstance(stored, tools.ToolResult):
                    await db.rollback()
                    if stored.outcome == "error:changed" and attempt + 1 < _ATTEMPTS:
                        continue
                    raise _refusal(stored)
                await db.execute(
                    "UPDATE file_proposals SET applied_version_id = ?, applied_number = ?,"
                    " applied_at = ? WHERE message_id = ? AND applied_version_id IS NULL",
                    (stored.version_id, stored.number, _now(), proposal.id),
                )
                await db.commit()
            except BaseException:
                if db.in_transaction:
                    await db.rollback()
                raise
        finally:
            await _release_placed(db, ctx, step.placed)
        logger.info(
            "proposal applied conversation=%s turn=%s proposal=%s entry=%s version=%s",
            conversation["id"],
            proposal.turn_id,
            proposal.id,
            stored.entry_id,
            stored.version_id,
        )
        return stored
    raise _Stop(409, "changed_since")


async def _change(
    db: aiosqlite.Connection, uid: str, conversation: aiosqlite.Row, proposal: _Proposal
) -> dict[str, Any] | None:
    """The applied version as a write tool row's ``change``."""
    row = {
        "id": proposal.id,
        "role": "tool",
        "tool_name": proposal.tool,
        "turn_id": proposal.turn_id,
        "tool_call_id": proposal.tool_call_id,
    }
    changes = await _tool_changes(db, uid, conversation["project_id"], [row])
    return changes.get(proposal.id)


@router.get("/conversations/{conversation_id}/proposals/{proposal_id}")
async def get_proposal(
    conversation_id: str,
    proposal_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """A proposal against the file as it is now: ``{id, path, action,
    file_id, reason, new_file, current, proposed, applied, can_apply,
    why_not, changed_since}``. ``path`` as the store spells it when it
    resolves, else the call's text cleaned; ``action`` ``write`` | ``edit`` |
    ``append``; ``reason`` ``carried`` | ``context`` and ``new_file`` (no
    file was at its path when it was proposed) the tool row's; ``file_id``
    and ``current`` — ``{version_id, number,
    text, truncated, size}``, ``text`` the first
    ``filestore.TEXT_PREVIEW_MAX_BYTES`` (``truncated``: the file, ``size``
    bytes, is longer) and empty for a file no longer text — the file its
    path names now (null: none); ``proposed`` ``{text}``, the file's text
    after applying it (once applied: the version it made), null when it
    can't apply (an edit's ``old_text`` no longer matches once, a size or
    path refusal) or can't be worked out; ``applied`` ``{version_id,
    number}`` once applied, else null; ``why_not`` null when ``can_apply``,
    else ``applied``, ``turn_running`` (its reply hasn't landed),
    ``bad_arguments`` (its stored call can't be read back), ``gone``
    (an edit's file doesn't exist), ``not_text``, ``path`` (its path can't
    be written: a bad path, or a folder there), ``too_large`` (the file or
    the result is over the size models may change), ``edit_no_match`` or
    ``no_change`` (the file reads so already), in that order;
    ``changed_since``: the file has a version newer than the proposal (its
    own reply's applied ones aside), or another file is at its path than
    when it was proposed, or none is where one was (renamed, moved or
    deleted since: ``current`` null, ``new_file`` false). Refusals only an
    apply meets (the quota, the disk, the caps) come from the apply. 404
    ``proposal not found`` for a missing or foreign one."""
    conversation = await usable_conversation(conversation_id, identity, db)
    proposal = await _one(db, identity.uid, conversation_id, proposal_id)
    return await _describe(request, db, identity.uid, conversation, proposal)


@router.post("/conversations/{conversation_id}/proposals/{proposal_id}/apply")
async def apply_proposal(
    conversation_id: str,
    proposal_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
    body: ApplyIn | None = None,
) -> dict[str, Any]:
    """Apply one proposal (module docstring): 200 ``{proposal, change}`` —
    the GET's shape after it, and the version as a write tool row's
    ``change``. 409 ``{error, message?, gone?}``: ``changed_since`` (a write_file over a
    file changed since, or an append_file whose file is gone, without
    ``confirm_changed``; ``gone`` true when no file is at its path now, the
    one it was proposed against renamed, moved or deleted), ``edit_no_match``,
    ``applied``, ``turn_running``; 422 ``{error, message}`` with the
    write's own refusal code (``path``, ``is_folder``, ``too_large``,
    ``quota``, ``low_disk``, ``too_many``, ``too_deep``, ``not_text``,
    ``gone``, ``no_change`` and the like); 503 ``{error: busy}`` when the
    store's write lock can't be had; 404 for a missing or foreign one.
    The project's feed gets a ``files`` event."""
    conversation = await usable_conversation(conversation_id, identity, db)
    proposal = await _one(db, identity.uid, conversation_id, proposal_id)
    confirm = body.confirm_changed if body is not None else False
    try:
        await _apply(request, db, identity.uid, conversation, proposal, confirm_changed=confirm)
    except _Stop as stop:
        if stop.status == 404:
            raise HTTPException(status_code=404, detail="proposal not found") from None
        raise stop.http() from None
    feed.files_changed(identity.uid, conversation["project_id"])
    proposal = await _one(db, identity.uid, conversation_id, proposal_id)
    return {
        "proposal": await _describe(request, db, identity.uid, conversation, proposal),
        "change": await _change(db, identity.uid, conversation, proposal),
    }


@router.post("/conversations/{conversation_id}/turns/{turn_id}/proposals/apply")
async def apply_turn_proposals(
    conversation_id: str,
    turn_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
    body: ApplyIn | None = None,
) -> dict[str, Any]:
    """Apply all: a reply's open proposals in the order they were made,
    each as one apply, stopping at the first that can't — one that would
    change nothing (``no_change``: the file reads so already) is passed
    over, left open, and so is one applied meanwhile (``applied``). 200
    ``{applied: [{proposal_id, change}], stopped}`` —
    ``stopped`` null, or ``{proposal_id, error}`` with the code a single
    apply would give (``busy`` included). ``confirm_changed`` holds for
    each. 404 ``turn not found`` unless ``turn_id`` started a turn of the
    chat (or it was taken back meanwhile)."""
    conversation = await usable_conversation(conversation_id, identity, db)
    async with db.execute(
        "SELECT 1 FROM messages WHERE id = ? AND conversation_id = ? AND turn_id = id",
        (turn_id, conversation_id),
    ) as cursor:
        if await cursor.fetchone() is None:
            raise HTTPException(status_code=404, detail="turn not found")
    confirm = body.confirm_changed if body is not None else False
    applied: list[dict[str, Any]] = []
    stopped: dict[str, str] | None = None
    for proposal in await _proposals(db, identity.uid, conversation_id, turn_id=turn_id):
        if proposal.applied is not None:
            continue
        try:
            await _apply(
                request, db, identity.uid, conversation, proposal, confirm_changed=confirm
            )
        except _Stop as stop:
            if stop.status == 404:
                # The reply was taken back meanwhile, with what this applied.
                raise HTTPException(status_code=404, detail="turn not found") from None
            if stop.error in ("no_change", "applied"):
                continue
            stopped = {"proposal_id": proposal.id, "error": stop.error}
            break
        applied.append(
            {
                "proposal_id": proposal.id,
                "change": await _change(db, identity.uid, conversation, proposal),
            }
        )
    if applied:
        feed.files_changed(identity.uid, conversation["project_id"])
    return {"applied": applied, "stopped": stopped}
