"""The turn runner: a turn's pre-flight (``plan_turn``) and its generation
task (``run_turn``), and what they need that is not HTTP — the loop over
the tool steps (``_run_step`` and its commit's helpers: the writes, the
pictures, the mail), the landing, every rollback, the history assembly
(``_assemble_history``) and the window's reckoning (the meter's
``_context_out``, a message's fit in another chat), which the routes share.

Every turn goes through ``plan_turn`` — the sweep, the refusals, the claim
checks, the availability probe, the fit check and the mail it carries —
whoever starts it: a person's send (``routes.conversations``, which maps a
``Refusal`` to its HTTP answer) or the scheduler (``bungalow.scheduler``,
which maps it to what becomes of the mail that dispatched it). It hands
``run_turn`` a ``TurnPlan``. The task runs detached on the hub
(``streamhub``) on its OWN DB connection, and reaches the app's state
through ``TurnPlan.app``: nothing here reads an HTTP ``Request``, so a turn
can start without one. The send route's docstring has the wire contract of
the send and its stream.

An automatic turn (``origin`` ``auto``) answers a request from another chat
of its project, or carries on from the answers to its own: its start row is
empty and ``origin='auto'``, it never touches the draft or the title, its
requests queue behind every person's at the send gate and get an idle
bound, and the piece that dispatched it is claimed with every condition the
scheduler checked, re-read in the start row's insert transaction (a miss
aborts silently, nothing written). How it ends decides what becomes of that
piece (``_auto_end``): a Stop gives up on the question (held for a hand
answer, the asker told at once), a failure of its own likewise with the
failure's code, a pause or a person's send puts it back to wait. Its landing
charges its chain (``mail.charge``), and so does a failure
(``mail.charge_ended``): the budget bounds a chain however its answers end.
"""

import asyncio
import contextlib
import dataclasses
import functools
import json
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

import aiosqlite
import httpx
from fastapi import FastAPI

from bungalow import (
    attachments,
    blobcrypt,
    codec,
    compaction,
    copies,
    diskfull,
    filestore,
    fork,
    keyring,
    limits,
    mail,
    modes,
    reasoning,
    sendgate,
    toolloop,
    tools,
    turns,
    upstream,
)
from bungalow.availability import check_availability
from bungalow.db import connect, db_path
from bungalow.feed import feed
from bungalow.log import logger
from bungalow.streamhub import AUTO, USER, Generation, Preflight, hub

# Bounds auto-generated titles at first send and renames alike (M3.5 for the
# latter: a persisted string is re-served on every list).
TITLE_MAX_CHARS = 60

# What the relayed ``done`` carries of the stream's own: its other keys
# (the finish as sent, usage's completion count, the cap, the calls) are
# the loop's to read, never buffered for subscribers.
DONE_KEYS = ("type", "content", "reasoning", "finish_reason", "prompt_tokens")

# History assembly under a model row without ``vision``: what replaces each
# image part inside its turn's text.
IMAGE_OMITTED_NOTE = "[image omitted: this model can't see images]"
PDF_OMITTED_NOTE = "[PDF omitted: this model can't see images, and a PDF is sent as page images]"
# Quarters of a finished reply's raw-write excess the meter takes off.
WRITE_EXCESS_SHARE = 3


class AttachmentUnavailable(Exception):
    """An upload the send named was gone or already claimed when the
    generation task tried to link it (``_link_attachments``): the route's
    check ran earlier, on another connection. A lost race, not a crash — the
    generation task gives it its own terminal event rather than the generic
    ``internal`` one."""


class MailUnavailable(Exception):
    """A send with no text and no attachments found none of the notes it
    was to carry still waiting when its start row was inserted (dismissed
    or taken meanwhile): it would carry nothing, so it stops there, before
    anything is written."""


class RequestUnavailable(Exception):
    """A request the send answers (``carry``) no longer waited when its
    start row was inserted — answered by another device's send, dismissed,
    or withdrawn since the pre-flight: the turn stops there, before
    anything is written."""


class AutoAborted(Exception):
    """An automatic turn's guarded claim missed in its insert transaction:
    what dispatched it was taken, dismissed or held, its chain paused, its
    project's automatic replies stopped or Project Mode turned off since
    the scheduler looked — or the conversation moved (``moved``: an Undo
    there). Rolled back whole: nothing written, nothing charged."""

    def __init__(self, moved: bool = False) -> None:
        super().__init__("moved" if moved else "missed")
        self.moved = moved


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _wire_calls(calls: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """A step row's calls as the detail and the buffered body carry them: a
    write call's ``arguments`` (its content) and a send_message call's (its
    message) clipped to ``tools.TOOL_PREVIEW_CHARS`` with
    ``arguments_chars`` the whole length — they ride every refetch; ``GET
    …/messages/{id}`` serves them whole."""
    if calls is None:
        return None
    out: list[dict[str, Any]] = []
    for call in calls:
        arguments = call.get("arguments")
        if (
            call.get("name") in (*tools.WRITE_TOOL_NAMES, tools.SEND_MESSAGE)
            and isinstance(arguments, str)
            and len(arguments) > tools.TOOL_PREVIEW_CHARS
        ):
            call = {
                **call,
                "arguments": arguments[: tools.TOOL_PREVIEW_CHARS],
                "arguments_chars": len(arguments),
            }
        out.append(call)
    return out


def _stored_calls(raw: Any) -> list[dict[str, Any]] | None:
    """A step row's ``tool_calls`` column as stored (``[{id, name,
    arguments, raw_arguments?}]``); None for any other row."""
    if raw is None:
        return None
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, list) else None


def _row_field(row: aiosqlite.Row | Mapping[str, Any], key: str) -> Any:
    # A stored row or the not-yet-stored new turn (a plain mapping without
    # every column); sqlite Rows raise IndexError for a missing key.
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


async def _conversation_attachments(
    conn: aiosqlite.Connection, conversation_id: str, *, latest: bool = False
) -> dict[str, list[aiosqlite.Row]]:
    """Linked attachments of every message in the conversation, grouped by
    message id, in upload order (``created_at, rowid`` — the one order every
    payload and the upstream history use). ONE query for the whole history:
    the detail route and history assembly both need every message's rows,
    so a per-message lookup would be N+1. ``token_estimate`` rides along for
    the meter's estimate path, which charges it instead of reading the file
    (``_history_message`` under ``estimate_only``), and a project file's
    version with it (``attachments.ATTACHMENT_ROW``); ``latest`` adds the
    file's current version, for the wire's ``project`` (the detail only)."""
    extra = (attachments.LATEST_COLS, attachments.LATEST_JOIN) if latest else ("", "")
    cursor = await conn.execute(
        f"SELECT {attachments.ATTACHMENT_ROW}{extra[0]} FROM attachments a"
        f" JOIN messages m ON m.id = a.message_id{attachments.VERSION_JOIN}{extra[1]}"
        " WHERE m.conversation_id = ? ORDER BY a.created_at, a.rowid",
        (conversation_id,),
    )
    grouped: dict[str, list[aiosqlite.Row]] = {}
    for row in await cursor.fetchall():
        grouped.setdefault(row["message_id"], []).append(row)
    return grouped


async def _link_attachments(
    conn: aiosqlite.Connection,
    uid: str,
    attachment_ids: list[str],
    message_id: str,
    project_id: str | None,
) -> None:
    """Claim the uploads for the user message — same transaction as its
    INSERT, so a failed send leaves them unlinked. The ownership/unlinked
    predicate is re-checked here, and so are the claim's project rule, its
    visible-version belt and its tool-origin belt: the route validated on
    another connection
    before the availability probe,
    and a concurrent send from the same user could have claimed an id in
    between. A short rowcount raises ``AttachmentUnavailable``; the
    transaction (the user-message INSERT included) rolls back with it."""
    if not attachment_ids:
        return
    placeholders = ",".join("?" * len(attachment_ids))
    cursor = await conn.execute(
        "UPDATE attachments SET message_id = ? WHERE user_uid = ? AND message_id IS NULL"
        f" AND origin IS NULL AND id IN ({placeholders}) AND (version_id IS NULL OR EXISTS ("
        "SELECT 1 FROM project_file_versions v WHERE v.id = attachments.version_id"
        " AND v.owner_uid = attachments.user_uid AND v.project_id IS ?"
        " AND v.hidden_at IS NULL AND v.entry_id IS NOT NULL))",
        (message_id, uid, *attachment_ids, project_id),
    )
    if cursor.rowcount != len(attachment_ids):
        raise AttachmentUnavailable("attachment not found")


async def _history_message(
    row: aiosqlite.Row | Mapping[str, Any],
    attachment_rows: Iterable[aiosqlite.Row],
    data_dir: Path,
    *,
    vision: bool,
    resend_reasoning: bool = False,
    estimate_only: bool = False,
    carried: Sequence[mail.Piece] = (),
) -> dict[str, Any]:
    """One upstream message from a stored row (or the not-yet-stored new
    turn as a mapping). A start row that carried mail (``carried``) is its
    labelled, fenced blocks, then the user's text under its own label — or,
    with no text, the label its attachments follow (``mail.render_turn_text``)
    — from the pieces' snapshots so the bytes never change; an automatic
    start row (``origin`` ``auto``) is its blocks then the line saying no
    one typed it; any other row starts from exactly its ``content``.
    Assistant turns and attachment-free user turns are
    plain strings (widest compatibility). Text attachments are inlined after
    the content (``inline_text_block``, fenced past any backtick run in the
    text so far); images turn the content into OpenAI content parts — a
    ``text`` part (omitted when there is no text: some APIs reject an empty
    text part) then one ``image_url`` data URL per image, read off the event
    loop — unless ``vision`` is off, in which case every image becomes
    ``IMAGE_OMITTED_NOTE`` in the text instead (no file is read): the model
    row lost its flag after the image was accepted, and an engine that
    cannot see images rejects the whole request, not the part. A stored
    file that has gone missing degrades the same way — a note in place of
    the file, image or text alike, so an attachment-only turn is never sent
    as the empty message some engines reject — with a metadata-only
    warning: one lost upload must not make every later turn of the
    conversation unsendable. M3.5: an assistant turn with a stored trace
    carries it as ``reasoning_content`` when ``resend_reasoning`` (the
    row's flag); otherwise stored reasoning is stripped. M4:
    ``estimate_only`` builds the same shape for ``est_prompt_tokens`` (the
    detail's meter) without reading any attachment FILE — an image part
    with an empty URL counts the same, and a text attachment is charged its
    stored ``token_estimate`` as filler characters: a conversation detail is
    fetched on open and after every generation, and must not decode every
    image nor re-read and re-fence every upload each time."""
    attachment_rows = list(attachment_rows)
    text: str = mail.render_turn_text(
        carried,
        row["content"],
        attached=bool(attachment_rows),
        automatic=_row_field(row, "origin") == AUTO,
    )
    image_urls: list[str] = []
    replaying = resend_reasoning and row["role"] == "assistant"
    trace = _row_field(row, "reasoning") if replaying else None
    replay = {"reasoning_content": trace} if trace else {}
    for att in attachment_rows:
        if att["kind"] == "document":
            # The PDF itself is never sent; its pages are the images. Without
            # vision, one note for the document stands in for all its pages.
            if not vision:
                text += "\n\n" + PDF_OMITTED_NOTE
            continue
        if att["kind"] == "image" and not vision:
            if _row_field(att, "source_id") is None:
                text += "\n\n" + IMAGE_OMITTED_NOTE
            continue
        try:
            if _row_field(att, "version_id") is not None:
                text += await _version_part(
                    att, data_dir, text, image_urls, estimate_only=estimate_only
                )
                continue
            path = attachments.stored_file(data_dir, att["stored_path"])
            if att["kind"] == "image" and estimate_only:
                image_urls.append("")
            elif att["kind"] == "image":
                image_urls.append(
                    await attachments.read_data_url(
                        path, att["mime"], _row_field(att, "sealed_for")
                    )
                )
            elif estimate_only:
                text += _estimate_filler(att)
            else:
                text += attachments.inline_text_block(
                    att["filename"],
                    await attachments.read_text(path, _row_field(att, "sealed_for")),
                    preceding=text,
                )
        except (OSError, ValueError, KeyError, blobcrypt.DamagedFile):
            logger.warning("attachment %s unreadable while building history", att["id"])
            text += f"\n\n[Attached file: {att['filename']} — no longer available]"
    if not image_urls:
        return {"role": row["role"], "content": text, **replay}
    parts: list[dict[str, Any]] = [{"type": "text", "text": text}] if text else []
    parts.extend({"type": "image_url", "image_url": {"url": url}} for url in image_urls)
    return {"role": row["role"], "content": parts, **replay}


def _estimate_filler(att: aiosqlite.Row | Mapping[str, Any]) -> str:
    """A text attachment under ``estimate_only``: the stored per-row count
    (``ceil(chars / CHARS_PER_TOKEN)``, written at upload or attach) instead
    of the file — as many filler characters as it stands for, so
    ``est_prompt_tokens``'s chars // 4 charges exactly that many tokens. The
    fence and the filename are not reconstructed — a few characters the
    meter can lose — and a detail GET reads no attachment."""
    stored = _row_field(att, "token_estimate") or 0
    return "x" * (attachments.CHARS_PER_TOKEN * int(stored))


async def _version_part(
    att: aiosqlite.Row | Mapping[str, Any],
    data_dir: Path,
    preceding: str,
    image_urls: list[str],
    *,
    estimate_only: bool,
) -> str:
    """A row made from a project file (it owns no bytes): an image or a page
    is its copy (``copies.row_copy``, typed from the file itself; a missing
    one is ``ValueError``), text the whole blob decoded with the version's
    encoding and sent as UTF-8 — the same bytes every turn. Returns the text
    to append; image URLs go into ``image_urls``. Raises ``OSError``,
    ``ValueError`` (a decode failure included) or ``KeyError`` (an encoding
    no reader writes) for the caller's note."""
    if att["kind"] == "image":
        if estimate_only:
            image_urls.append("")
            return ""
        copy = copies.row_copy(data_dir, att)
        if copy is None:
            raise ValueError("no copy")
        sealed = filestore.sealing(_row_field(att, "v_project"))
        image_urls.append(await attachments.read_data_url(copy, copies.mime_of(copy), sealed))
        return ""
    if estimate_only:
        return _estimate_filler(att)
    blob = filestore.blob_path(data_dir, _row_field(att, "v_blob"))
    body = await asyncio.to_thread(
        filestore.read_text, blob, _row_field(att, "v_encoding"), _row_field(att, "v_project")
    )
    return attachments.inline_text_block(att["filename"], body, preceding=preceding)


def _active_summary(
    conversation: aiosqlite.Row | Mapping[str, Any], message_rows: Sequence[Mapping[str, Any]]
) -> tuple[str, str] | None:
    """``(summary, cutoff message id)`` when the conversation's summary
    applies — text stored AND its seam message still among ``message_rows``
    (``summary_upto_message_id`` goes NULL with the message, migration 007) —
    else None: an unplaceable summary is ignored everywhere, payload and
    detail alike, rather than applied at a guessed seam."""
    summary, cutoff_id = conversation["summary"], conversation["summary_upto_message_id"]
    if not summary or cutoff_id is None:
        return None
    if not any(row["id"] == cutoff_id for row in message_rows):
        return None
    return summary, cutoff_id


def _in_flight_rows(
    rows: Sequence[aiosqlite.Row], turn_id: str | None
) -> list[aiosqlite.Row]:
    """``rows`` without the rows of the turn a running send is writing, its
    starting row kept: the stream's replay owns the rest until the turn
    lands. Everything when ``turn_id`` is None."""
    if turn_id is None:
        return list(rows)
    return [
        row for row in rows if _row_field(row, "turn_id") != turn_id or row["id"] == turn_id
    ]


@dataclass
class Layout:
    """What ``_assemble_history`` reports about the payload it built: the
    index of the message carrying each stored row, and — when the latest
    reply sits inside a flattened tool turn — the measured tail estimated
    from rows (``upstream.prompt_size``'s ``tail_tokens``), since the merged
    message holds steps and results the reply's own count already has."""

    positions: dict[str, int] = field(default_factory=dict)
    tail_tokens: int | None = None
    # Whether any row it carried is a tool row.
    tool_rows: bool = False
    # The tool turns it flattened while the tools stay offered (view_file
    # no longer is): their step traces aren't replayed.
    flat_turns: set[Any] = field(default_factory=set)
    # The running reply's refused writes it replayed as sent (``_raw_calls``).
    raw: set[Any] = field(default_factory=set)
    # Whether it replayed one of the running reply's ok writes as sent, and
    # what those took beyond their stand-ins (``est_prompt_tokens``' chars/4).
    raw_writes: bool = False
    raw_write_excess: int = 0


def _is_step(row: Mapping[str, Any]) -> bool:
    return row["role"] == "assistant" and _row_field(row, "tool_calls") is not None


def _tool_part(row: Mapping[str, Any]) -> bool:
    """A step row or a tool row: never a turn's seam, never flattened alone."""
    return row["role"] == "tool" or _is_step(row)


async def _assemble_history(
    conn: aiosqlite.Connection,
    conversation_id: str,
    data_dir: Path,
    *,
    vision: bool,
    new_turn: Mapping[str, Any] | None = None,
    new_attachment_rows: Iterable[aiosqlite.Row] = (),
    new_mail: Sequence[mail.Piece] = (),
    system_prompt: str | None = None,
    resend_reasoning: bool = False,
    summary: tuple[str, str] | None = None,
    until_message_id: str | None = None,
    estimate_only: bool = False,
    collect: list[Any] | None = None,
    omit_turn: str | None = None,
    running_turn_id: str | None = None,
    flatten_tools: bool = False,
    layout: Layout | None = None,
    picture_tokens: int = attachments.IMAGE_TOKEN_ESTIMATE,
    pictures: bool = False,
    writes: bool = False,
    raw_arguments: bool = True,
    raw_writes: bool = True,
) -> tuple[list[dict[str, Any]], int, int]:
    """The upstream ``messages`` for a send — a leading ``system`` message
    when ``system_prompt`` is not None (M3: the conversation's snapshot, so
    the fit check charges it), every stored turn (content only unless
    ``resend_reasoning``, M3.5: then each assistant turn's stored trace rides
    as ``reasoning_content``, which the fit check charges too) in the shapes
    ``_history_message`` documents, then ``new_turn`` with its claimed
    uploads (M4: None appends no turn — the detail's estimate of the
    would-be payload) — plus how many image attachments were omitted under
    ``vision=False``. Built on the request connection BEFORE the user
    message is inserted: the fit check needs it, and the generation task
    reuses it rather than re-reading every file (sends serialize per
    conversation, so nothing can land in between).

    M4 compaction: with ``summary`` (``_active_summary``'s pair) the stored
    turns up to and including the cutoff message are OMITTED and the block
    ``compaction.summary_block`` is merged into the one system message —
    after the prompt, separated by a blank line, or alone without one
    (``compaction.system_content``); not a second system message (chat
    templates disagree about one) and not an assistant turn (a trace-less
    assistant turn after it stops a replaying model's reasoning —
    measured), and the kept tail
    keeps its traces under ``resend_reasoning`` exactly as before.
    ``until_message_id`` truncates the kept turns after that message — the
    summarization request itself, which covers the turns between the old
    cutoff and the new one. ``estimate_only`` skips image reads (see
    ``_history_message``). ``collect`` receives every project-file image row
    charged (vision on: top-level images and pages), for
    ``copies.remake``. ``omit_turn`` leaves out the rows of that turn but
    its first — the detail's view while the turn is still being written
    (``_in_flight_rows``).

    Tool turns: a step row is replayed as the assistant message with its
    ``tool_calls`` (``toolloop.step_message``) and each tool row as a
    ``tool`` message (``toolloop.tool_message``); the rows of
    ``running_turn_id`` carry their traces whatever ``resend_reasoning``
    says. ``flatten_tools`` (the summarization request, and a chat whose
    model can't use tools now) instead makes each tool turn ONE assistant
    message — every step's text, each call and its fenced result, then the
    answer, with only the answer's trace under ``resend_reasoning`` — so
    roles alternate as in a chat without tools. ``layout`` receives each
    row's payload index and a flattened payload's measured tail, each
    picture in it at ``picture_tokens`` (the chat model's
    ``attachments.picture_cost``).

    Tool pictures (the attachment rows of a tool row): with ``pictures`` —
    the turn offers ``view_file``, snapshotted with ``vision`` — a tool
    message with pictures is content parts, its text then the pictures in
    page order, made from the same copies every time (``_tool_message``),
    weighed and collected like attachments; one that can't be made again is
    its own note. Otherwise they are notes (``_pictures_note``), never
    weighed; without ``vision`` they count among the omitted images. A
    finished turn that called one of the tools not offered now — ``view_file``
    without ``pictures``, a write tool without ``writes`` — is flattened
    whole (``layout.flat_turns``), so no template is sent a call to a tool it
    wasn't declared.

    Writes: a replayed ``write_file`` content or ``append_file`` text whose
    result was ``ok`` replays as sent within the running turn, up to
    ``toolloop.WRITE_REPLAY_CAP`` characters (``toolloop.replays_raw``; never
    in a turn in ``_relayed_turns``, and not with ``raw_writes`` False, for a
    request the raw replay would put over the room; ``layout.raw_writes``
    reports whether any went raw), and otherwise is its stand-in
    (``toolloop.replayed_call``: the size, and the version it saved) — the
    meter and the gate count what is sent; a write kept as a proposal is always
    its own stand-in saying so, and once applied its result adds the
    version it made (``toolloop.applied_line``); any other write that
    failed or didn't run replays as stored — but in a turn that carried
    another chat's words, or came after one that did (``_relayed_turns``),
    as its "not saved" stand-in. Within the running turn, those refused
    writes, proposals included, replay as the model sent them, newest first
    within ``toolloop.PROPOSAL_RAW_BUDGET`` (``toolloop.raw_calls``; under
    ``toolloop.RAW_ARGUMENTS``, and ``raw_arguments``: False for a request
    the raw replay alone would put over the room; ``layout.raw`` reports
    the set). A flattened write call is a line saying
    what it asked for, never its content (``toolloop.called_line``; a
    refused edit's new text in such a turn its stand-in).

    Mail: each stored start row carries the pieces linked to it (one query,
    ``mail.carried_by``), ``new_turn`` those of ``new_mail`` — rendered
    before its text (``_history_message``); user rows are never flattened,
    so a summary request carries them too."""
    cursor = await conn.execute(
        "SELECT id, role, content, reasoning, turn_id, tool_calls, tool_call_id, tool_name,"
        " tool_status, tool_summary, origin, copied_from FROM messages WHERE conversation_id = ?"
        " ORDER BY created_at, rowid",
        (conversation_id,),
    )
    message_rows = _in_flight_rows(await cursor.fetchall(), omit_turn)
    summary_text: str | None = None
    kept: list[Mapping[str, Any]] = list(message_rows)
    if summary is not None:
        summary_text, cutoff_id = summary
        _, kept = compaction.split_at_cutoff(message_rows, cutoff_id)
    if until_message_id is not None:
        # The compaction route computed this id from the same rows; a miss is
        # a programming error, not a payload to guess at.
        index = next((i for i, row in enumerate(kept) if row["id"] == until_message_id), None)
        if index is None:
            raise ValueError("until_message_id is not among the kept messages")
        kept = kept[: index + 1]
    linked = await _conversation_attachments(conn, conversation_id)
    carried = await mail.carried_by(conn, conversation_id)
    turns: list[tuple[Mapping[str, Any], list[aiosqlite.Row]]] = [
        (row, linked.get(row["id"], [])) for row in kept
    ]
    if new_turn is not None:
        turns.append((new_turn, list(new_attachment_rows)))
    history: list[dict[str, Any]] = []
    system = compaction.system_content(system_prompt, summary_text)
    if system is not None:
        history.append({"role": "system", "content": system})
    omitted = 0
    # M8.9: the stored bytes of every image that goes on the wire (none when
    # vision is off: those become notes) — what the send gate weighs (times
    # sendgate.WEIGHT_FACTOR) before the files are read; known from the rows,
    # so the estimate-only pass reports it too.
    image_bytes = 0
    layout = layout if layout is not None else Layout()
    results = {
        (_row_field(row, "turn_id"), row["tool_call_id"]): row
        for row, _ in turns
        if row["role"] == "tool"
    }
    layout.tool_rows = bool(results)
    relayed_turns = _relayed_turns(message_rows, carried)
    raw = _raw_calls(turns, results, running_turn_id, relayed_turns) if raw_arguments else set()
    layout.raw = raw
    # Finished turns calling one of the tools that isn't offered now: sent as
    # text, like a chat's turns once its model lost the tools.
    viewed_turns: set[Any] = set()
    if not flatten_tools:
        unoffered = set(tools.KNOWN_TOOL_NAMES) - set(tools.offered_names(pictures, writes))
        viewed_turns = {
            _row_field(row, "turn_id")
            for row, _ in turns
            if row["role"] == "tool"
            and row["tool_name"] in unoffered
            and _row_field(row, "turn_id") != running_turn_id
        }
    layout.flat_turns = viewed_turns
    saved = await _saved_versions(
        conn,
        conversation_id,
        {
            row["id"]: _row_field(row, "copied_from")
            for row, _ in turns
            if row["role"] == "tool" and row["tool_name"] in (tools.WRITE_FILE, tools.APPEND_FILE)
        },
    )
    applied = await _applied_lines(
        conn,
        conversation_id,
        [
            row["id"]
            for row, _ in turns
            if row["role"] == "tool" and row["tool_name"] in tools.WRITE_TOOL_NAMES
        ],
    )
    merged: dict[str, Any] | None = None
    merged_turn: str | None = None
    merged_at: set[int] = set()
    consumed: set[str] = set()
    # Where each flattened row's part begins in its merged message.
    offsets: dict[str, int] = {}
    for row, attachment_rows in turns:
        row_id = _row_field(row, "id")
        turn_id = _row_field(row, "turn_id")
        running = running_turn_id is not None and turn_id == running_turn_id
        flat = flatten_tools or (turn_id is not None and turn_id in viewed_turns)
        if flat and (
            _tool_part(row)
            or (row["role"] == "assistant" and merged is not None and turn_id == merged_turn)
        ):
            if row["role"] == "tool" and not vision:
                omitted += sum(1 for att in attachment_rows if att["kind"] == "image")
            if merged is None or merged_turn != turn_id:
                merged = {"role": "assistant", "content": ""}
                merged_turn = turn_id
                history.append(merged)
                merged_at.add(len(history) - 1)
            layout.positions[row_id] = len(history) - 1
            offsets[row_id] = len(merged["content"])
            pieces: list[str] = []
            if _is_step(row):
                pieces.append(row["content"])
                for call in _stored_calls(row["tool_calls"]) or []:
                    result = results.get((turn_id, call.get("id")))
                    line = call
                    # An edit's line quotes its new text: a refused one's is
                    # its stand-in in a relayed turn.
                    if result is not None and call.get("name") == tools.EDIT_FILE:
                        if _relayed_write(result):
                            line = toolloop.replayed_call(call, written=False)
                        elif turn_id in relayed_turns and _refused_write(result):
                            line = toolloop.replayed_call(call, refused=True)
                    pieces.append(toolloop.called_line(line))
                    if result is not None:
                        consumed.add(result["id"])
                        # Fenced against this step's own text too: a fence the
                        # model left open must not swallow the result.
                        preceding = "\n\n".join(p for p in (merged["content"], *pieces) if p)
                        pieces.append(
                            _flattened_result(
                                result,
                                preceding,
                                linked.get(result["id"], ()),
                                note=applied.get(result["id"], ""),
                            )
                        )
            elif row["role"] == "tool":
                if row["id"] not in consumed:
                    pieces.append(
                        _flattened_result(
                            row, merged["content"], attachment_rows, note=applied.get(row["id"], "")
                        )
                    )
            else:
                pieces.append(row["content"])
                if resend_reasoning and row["reasoning"]:
                    merged["reasoning_content"] = row["reasoning"]
            merged["content"] = "\n\n".join(part for part in (merged["content"], *pieces) if part)
            if row["role"] == "assistant" and not _is_step(row):
                merged = None  # the answer closes the turn
            continue
        merged = None
        if row["role"] == "tool":
            history.append(
                await _tool_message(
                    row,
                    attachment_rows,
                    data_dir,
                    pictures=pictures,
                    estimate_only=estimate_only,
                    note=applied.get(row["id"], ""),
                )
            )
        elif _is_step(row):
            calls = []
            for call in _stored_calls(row["tool_calls"]) or []:
                result = results.get((turn_id, call.get("id")))
                if result is not None and _row_field(result, "tool_status") == "ok":
                    if (
                        raw_writes
                        and turn_id not in relayed_turns
                        and toolloop.replays_raw(call, running=running)
                    ):
                        if layout is not None:
                            layout.raw_writes = True
                            standing = toolloop.replayed_call(call, number=saved.get(result["id"]))
                            extra = len(call.get("arguments") or "") - len(
                                standing.get("arguments") or ""
                            )
                            layout.raw_write_excess += max(extra, 0) // 4
                    else:
                        call = toolloop.replayed_call(call, number=saved.get(result["id"]))
                elif result is not None and _no_room_write(result):
                    call = toolloop.replayed_call(call, saved=False)
                elif (row_id, call.get("id")) in raw:
                    pass  # as the model sent it, within its own reply
                elif result is not None and _relayed_write(result):
                    call = toolloop.replayed_call(call, written=False)
                elif turn_id in relayed_turns and result is not None and _refused_write(result):
                    call = toolloop.replayed_call(call, refused=True)
                calls.append(call)
            history.append(
                toolloop.step_message(
                    row["content"], row["reasoning"] if running or resend_reasoning else None, calls
                )
            )
        else:
            history.append(
                await _history_message(
                    row,
                    attachment_rows,
                    data_dir,
                    vision=vision,
                    resend_reasoning=resend_reasoning or running,
                    estimate_only=estimate_only,
                    carried=(
                        new_mail
                        if row is new_turn
                        else carried.get(row_id, ()) if row["role"] == "user" else ()
                    ),
                )
            )
        if row_id is not None:
            layout.positions[row_id] = len(history) - 1
        if not vision:
            omitted += sum(1 for att in attachment_rows if att["kind"] == "image")
        elif row["role"] != "tool" or pictures:
            image_bytes += sum(
                int(att["size"]) for att in attachment_rows if att["kind"] == "image"
            )
            if collect is not None:
                collect.extend(
                    att
                    for att in attachment_rows
                    if att["kind"] == "image" and _row_field(att, "version_id") is not None
                )
    latest = next((row for row in reversed(kept) if row["role"] == "assistant"), None)
    at = layout.positions.get(latest["id"]) if latest is not None else None
    if at is not None and at in merged_at:
        if _is_step(latest):
            # A turn the change limit ended: that step's calls and results
            # came after its count too.
            own = {"content": history[at]["content"][offsets[latest["id"]] :]}
        else:
            trace = latest["reasoning"] if resend_reasoning else None
            own = {"content": latest["content"], **({"reasoning_content": trace} if trace else {})}
        layout.tail_tokens = upstream.est_prompt_tokens([own]) + upstream.est_prompt_tokens(
            history[at + 1 :], picture_tokens=picture_tokens
        )
    return history, omitted, image_bytes


def _no_room_write(result: Mapping[str, Any]) -> bool:
    """A write tool row answered "no room" (``tools.no_room_write_result``)."""
    return (
        _row_field(result, "tool_name") in tools.WRITE_TOOL_NAMES
        and _row_field(result, "tool_summary") == tools.NO_ROOM_WRITE_SUMMARY
    )


def _refused_write(result: Mapping[str, Any]) -> bool:
    """A write tool row that stored nothing for another reason than room:
    a proposal, a refusal (changes used up or taken, no usage, not run) or
    an error."""
    return (
        _row_field(result, "tool_name") in tools.WRITE_TOOL_NAMES
        and _row_field(result, "tool_status") != "ok"
        and not _no_room_write(result)
    )


def _relayed_turns(
    rows: Sequence[Mapping[str, Any]], carried: Mapping[str, Sequence[Any]]
) -> set[Any]:
    """The turns whose replies ran under the relayed rule, as the rows tell:
    from the first start row that carried another chat's words on (later
    ones held them in their history or summary), and any holding a
    proposal."""
    out: set[Any] = set()
    held = False
    for row in rows:
        turn_id = _row_field(row, "turn_id")
        held = held or (row["role"] == "user" and row["id"] in carried)
        if turn_id is not None and (
            held or _row_field(row, "tool_summary") in tools.RELAYED_SUMMARIES
        ):
            out.add(turn_id)
    return out


def _raw_calls(
    turns: Sequence[tuple[Mapping[str, Any], Any]],
    results: Mapping[tuple[Any, Any], Mapping[str, Any]],
    running_turn_id: str | None,
    relayed_turns: set[Any],
) -> set[tuple[Any, Any]]:
    """The running turn's refused writes replayed as the model sent them
    (``toolloop.raw_calls``), as (step row id, call id): none outside a
    relayed running turn, or with ``toolloop.RAW_ARGUMENTS`` off."""
    if not toolloop.RAW_ARGUMENTS or running_turn_id is None:
        return set()
    if running_turn_id not in relayed_turns:
        return set()
    refused: list[tuple[tuple[Any, Any], Mapping[str, Any]]] = []
    for row, _ in turns:
        if _row_field(row, "turn_id") != running_turn_id or not _is_step(row):
            continue
        for call in _stored_calls(row["tool_calls"]) or []:
            result = results.get((running_turn_id, call.get("id")))
            if result is not None and _refused_write(result):
                refused.append(((row["id"], call.get("id")), call))
    return toolloop.raw_calls(refused, toolloop.PROPOSAL_RAW_BUDGET)


def _relayed_write(result: Mapping[str, Any]) -> bool:
    """A write tool row kept as a proposal, or found proposed already
    (``tools.relayed_result``)."""
    return (
        _row_field(result, "tool_name") in tools.WRITE_TOOL_NAMES
        and _row_field(result, "tool_summary") in tools.RELAYED_SUMMARIES
    )


async def proposal_file(
    conn: aiosqlite.Connection, project_id: str | None, uid: str, path: str
) -> str | None:
    """The file a proposal's path names now: what applying it would change
    (None: no such file, or no project)."""
    if project_id is None:
        return None
    target = await filestore.resolve_for_write(conn, project_id, uid, path)
    return target.entry_id if isinstance(target, filestore.WriteTarget) else None


async def _proposal_target(
    conn: aiosqlite.Connection, context: tools.ToolContext, call: upstream.StepCall
) -> dict[str, Any]:
    """A new proposal's ``path`` — as the store spells it when it resolves,
    else as the call gave it, cleaned — its ``action``, its ``file_id``, its
    ``reason`` (``context.relayed_reason``) and ``new_file`` (no file there
    when proposed)."""
    raw = (tools.proposable(call) or {}).get("path", "")
    target = await filestore.resolve_for_write(conn, context.project_id, context.uid, raw)
    if isinstance(target, filestore.WriteTarget):
        path, file_id = target.path, target.entry_id
    else:
        path, file_id = upstream.clean_model_text(str(raw), filestore.PATH_MAX_CHARS), None
    return {
        "path": path,
        "action": tools.PROPOSAL_ACTIONS[call.name],
        "file_id": file_id,
        "reason": context.relayed_reason or tools.RELAYED_CARRIED,
        "new_file": file_id is None,
    }


async def _applied_lines(
    conn: aiosqlite.Connection, conversation_id: str, message_ids: Sequence[str]
) -> dict[str, str]:
    """The line each of these write tool rows' applied proposal adds to its
    replayed result (``toolloop.applied_line``)."""
    lines: dict[str, str] = {}
    for start in range(0, len(message_ids), 500):
        chunk = message_ids[start : start + 500]
        cursor = await conn.execute(
            "SELECT p.message_id, p.applied_number, p.path FROM file_proposals p"
            " JOIN messages m ON m.id = p.message_id WHERE m.conversation_id = ?"
            " AND p.applied_version_id IS NOT NULL"
            f" AND p.message_id IN ({','.join('?' * len(chunk))})",
            (conversation_id, *chunk),
        )
        lines.update(
            {
                row["message_id"]: toolloop.applied_line(int(row["applied_number"]), row["path"])
                for row in await cursor.fetchall()
            }
        )
    return lines


async def _saved_versions(
    conn: aiosqlite.Connection, conversation_id: str, rows: Mapping[str, str | None]
) -> dict[str, int]:
    """The version number each of these write tool rows saved, while that
    version exists. ``rows`` maps each row's id to the row it was copied
    from (a fork's: the original row, through any chain of forks), else
    None: a copy reads that row's version, wherever its chat is now, among
    this chat's owner's versions — for the number in its replay only."""
    saved: dict[str, int] = {}
    own = [row_id for row_id, source in rows.items() if source is None]
    for start in range(0, len(own), 500):
        chunk = own[start : start + 500]
        cursor = await conn.execute(
            "SELECT message_id, number FROM project_file_versions WHERE conversation_id = ?"
            f" AND message_id IN ({','.join('?' * len(chunk))})",
            (conversation_id, *chunk),
        )
        saved.update({row["message_id"]: int(row["number"]) for row in await cursor.fetchall()})
    copies = {source: row_id for row_id, source in rows.items() if source is not None}
    sources = list(copies)
    for start in range(0, len(sources), 500):
        chunk = sources[start : start + 500]
        cursor = await conn.execute(
            "SELECT message_id, number FROM project_file_versions WHERE owner_uid ="
            " (SELECT user_uid FROM conversations WHERE id = ?)"
            f" AND message_id IN ({','.join('?' * len(chunk))})",
            (conversation_id, *chunk),
        )
        saved.update(
            {copies[row["message_id"]]: int(row["number"]) for row in await cursor.fetchall()}
        )
    return saved


def _flattened_result(
    row: Mapping[str, Any], preceding: str, shown: Sequence[Any] = (), *, note: str = ""
) -> str:
    """A tool row's result inside a flattened turn: labelled as the project's
    output and fenced like an attachment, then the note for any pictures it
    showed, then ``note`` (an applied proposal's line)."""
    text = toolloop.result_label(row["tool_name"]) + attachments.inline_text_block(
        row["tool_name"] or "tool", row["content"], preceding=preceding
    )
    text += "\n\n" + _pictures_note(shown) if shown else ""
    return text + ("\n\n" + note if note else "")


def _pictures_note(shown: Sequence[Any]) -> str:
    """What stands for a tool result's pictures when they aren't sent (a
    summary, a flattened turn, a model that lost vision or the picture
    setting): which pictures of which file were shown."""
    document = next((att for att in shown if att["kind"] == "document"), None)
    if document is None:
        return f"[{shown[0]['filename']} was shown to the model as a picture; not re-sent]"
    pages = sorted(
        att["page"] for att in shown if _row_field(att, "source_id") == document["id"]
    )
    what = tools.pages_phrase(pages) if pages else "pages"
    was = "was shown to the model as a picture" if len(pages) == 1 else (
        "were shown to the model as pictures"
    )
    return f"[{what} of {document['filename']} {was}; not re-sent]"


def _missing_picture_note(att: Any, shown: Sequence[Any]) -> str:
    """A tool picture that couldn't be made again."""
    source = _row_field(att, "source_id")
    if source is None:
        return f"[{att['filename']} couldn't be shown again: its picture couldn't be made]"
    document = next((row for row in shown if row["id"] == source), None)
    name = document["filename"] if document is not None else "the PDF"
    return f"[page {att['page']} of {name} couldn't be shown again: its picture couldn't be made]"


async def _tool_message(
    row: Mapping[str, Any],
    shown: Sequence[Any],
    data_dir: Path,
    *,
    pictures: bool,
    estimate_only: bool,
    note: str = "",
) -> dict[str, Any]:
    """A tool row as the next request replays it: its text — ``note`` (an
    applied proposal's line) after it — or, when it showed pictures and
    they are sent, content parts, the text then the pictures in page order
    from their copies (an empty URL under ``estimate_only``), then
    ``tools.PICTURES_LABEL``; a picture that can't be made again adds its
    own note to the text, and pictures not sent are one note."""
    text: str = row["content"] + ("\n\n" + note if note else "")
    if not shown:
        return toolloop.tool_message(row["tool_call_id"], row["tool_name"], text)
    if not pictures:
        return toolloop.tool_message(
            row["tool_call_id"], row["tool_name"], f"{text}\n\n{_pictures_note(shown)}"
        )
    urls: list[str] = []
    for att in shown:
        if att["kind"] != "image":
            continue
        try:
            await _version_part(att, data_dir, "", urls, estimate_only=estimate_only)
        except (OSError, ValueError, KeyError, blobcrypt.DamagedFile):
            logger.warning("tool picture %s unreadable while building history", att["id"])
            text += "\n\n" + _missing_picture_note(att, shown)
    if not urls:
        return toolloop.tool_message(row["tool_call_id"], row["tool_name"], text)
    parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
    parts.extend({"type": "image_url", "image_url": {"url": url}} for url in urls)
    parts.append({"type": "text", "text": tools.PICTURES_LABEL})
    return toolloop.tool_message(row["tool_call_id"], row["tool_name"], parts)


# The ``finish_reason`` values stored on an answer row; ``stop`` and
# ``tool_calls`` (and anything else) store NULL.
STORED_FINISH_REASONS = frozenset({"length", "content_filter", upstream.CUT})


async def _insert_message(
    conn: aiosqlite.Connection, conversation_id: str, message: dict[str, Any]
) -> None:
    calls = message.get("tool_calls")
    project_id = await codec.project_of(conn, conversation_id)

    def sealed(value: Any) -> Any:
        return codec.seal(project_id, value)

    await conn.execute(
        "INSERT INTO messages (id, conversation_id, role, content, reasoning,"
        " reasoning_enabled, reasoning_level, streamed, prompt_tokens, created_at,"
        " turn_id, tool_calls, tool_call_id, tool_name, tool_status, tool_summary,"
        " tools_hash, tools_est, origin, chain_id, finish_reason, raw_write_excess)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            message["id"],
            conversation_id,
            message["role"],
            sealed(message["content"]),
            sealed(message["reasoning"]),
            int(message["reasoning_enabled"]),
            message["reasoning_level"],
            int(message["streamed"]),
            message.get("prompt_tokens"),
            message["created_at"],
            message.get("turn_id"),
            # ASCII-escaped: a lone surrogate from an engine can't reach the bind.
            sealed(json.dumps(calls)) if calls is not None else None,
            message.get("tool_call_id"),
            message.get("tool_name"),
            message.get("tool_status"),
            sealed(message.get("tool_summary")),
            message.get("tools_hash"),
            message.get("tools_est"),
            # Stored on an automatic turn's start row only; NULL is the user's.
            AUTO if message.get("origin") == AUTO else None,
            message.get("chain_id"),
            # Only an end that was not a normal stop (migration 025).
            message.get("finish_reason")
            if message.get("finish_reason") in STORED_FINISH_REASONS
            else None,
            message.get("raw_write_excess") or None,
        ),
    )


def _smaller_shape(shape: int, laid: Layout) -> int:
    """The next smaller of a reply's replay shapes that would change what the
    request laid out in ``laid`` holds; 0 when none does."""
    if shape == 0 and laid.raw_writes:
        return 1
    return 2 if shape < 2 and laid.raw else 0


def _pending_noter(generation: Generation, step: int = 1) -> asyncio.Task[None]:
    """M8.14: the wait line for a request that is out but has no first event
    after ``MODEL_PENDING_AFTER_S`` — the model is prefilling or busy with
    other requests, Bungalow's or another client's. Cancelled by the caller
    at the first event (and in its finally). ``step`` is the reply's request
    it waits on: from the second, the line says the reply is continuing."""

    async def note() -> None:
        await asyncio.sleep(sendgate.MODEL_PENDING_AFTER_S)
        if generation.settling:
            return  # a failure already landed; its rollback is not a wait
        notice = sendgate.wait_notice(sendgate.MODEL_PENDING_NOTICE, step)
        await generation.append({"type": "notice", **notice})

    return asyncio.create_task(note())


async def _admit(
    generation: Generation,
    weight: int,
    notices: list[dict[str, Any]] | None = None,
    step: int = 1,
) -> int:
    """Take ``weight`` from the send gate for this generation, appending
    ``QUEUED_NOTICE`` when the wait passes ``NOTICE_AFTER_S`` (the reader
    sees why nothing is arriving) — to the stream every time, and once to
    ``notices`` so the buffered response carries it too. ``step`` as for
    ``_pending_noter``. An automatic generation waits behind every
    person's (``automatic``). Returns what is held — the caller's to
    release once the response is open, or in its finally."""
    if weight <= 0:
        return 0

    async def note() -> None:
        await asyncio.sleep(sendgate.NOTICE_AFTER_S)
        notice = sendgate.wait_notice(sendgate.QUEUED_NOTICE, step)
        if notices is not None and not any(n["code"] == notice["code"] for n in notices):
            notices.append(notice)
        await generation.append({"type": "notice", **notice})

    noter = asyncio.create_task(note())
    try:
        if generation.origin == AUTO:
            await sendgate.gate.acquire(weight, automatic=True)
        else:
            await sendgate.gate.acquire(weight)
    finally:
        noter.cancel()
    return weight


# Moved to ``turns``; kept under this name, which the turn, the send, Undo
# and the suites call through.
_return_to_draft = turns.return_to_draft


async def _run_step(
    generation: Generation,
    conn: aiosqlite.Connection,
    context: tools.ToolContext,
    turn: toolloop.TurnState,
    done: Mapping[str, Any],
    calls: Sequence[upstream.StepCall],
    *,
    size: int,
    raw_excess: int = 0,
    room: int,
    limit: int,
    message: Any,
    stamp: tuple[str | None, int | None],
    holder: dict[str, Any],
    per_picture: int = attachments.IMAGE_TOKEN_ESTIMATE,
    ends_kept: bool = False,
    land: Callable[[aiosqlite.Connection], Awaitable[Any]] | None = None,
    kept_end: str = toolloop.CHANGES_LIMIT,
) -> None:
    """One tool step, after its request asked for ``calls``: the loop guard
    (a third identical call ends the turn before anything runs), the
    ``tool_call`` events, the calls run in listed order — at most
    ``tools.STEP_CALLS_MAX``, the rest answered "not run" — each within its
    share of the room (``toolloop.Allocation``) with its markers, then the
    step row and its tool rows in ONE transaction (a call and its results
    land together: engines reject orphans) and, once committed, the
    ``tool_result`` events. No write lock is held while a file is read.

    A view_file call is given its picture room first: the window's share,
    each picture at ``per_picture``, what the step (``STEP_PICTURES_MAX``)
    and the reply (``REPLY_PICTURES_MAX``) still allow, and the bytes one
    send can carry less what the conversation carries now; once a call
    finds the pictures used up, later ones get the same answer without
    running. Its pictures become attachment rows on its tool row
    (``origin`` ``tool``), written in the step's transaction — taken with
    ``BEGIN IMMEDIATE``, the lock every file delete takes, and each version
    re-checked visible and live first: a file deleted meanwhile turns that
    result into the "no longer available" one, never a failed insert.

    A write call chains on an earlier write of its file in the step and
    places its blob (``tools.StepWrites``); a read, list, search or view
    after it is deferred to the next step (stored ``deferred``, never
    counted by the loop guard). Past the reply's change budget, or when the
    reply came without usage although the endpoint asks for it, a write is
    answered without running. Its version is stored under the same
    ``BEGIN IMMEDIATE`` after the belt (``_commit_writes``); the blobs it
    placed are released after the commit or the rollback, whatever became
    of the results. The write that takes the reply's last change carries
    the note saying so, and the model counts as told. In a relayed reply
    (``context.relayed``) every well-formed write among the first
    ``tools.STEP_CALLS_MAX`` is kept as a proposal instead of running
    (``tools.relayed_result``), its ``file_proposals`` row stored with its
    tool row: the reply's first told why, later ones briefly, an identical
    repeat (``TurnState.proposed``) that it is proposed already with no row
    of its own; none but the first counted by the loop guard
    (``TurnState.relayed_refusals``), every one by the kept end on a
    repeated proposal (``TurnState.proposal_counts``). Each proposal takes
    one of the reply's changes as a write would (``TurnState.proposals``):
    past them, or with no usage reported, it is answered as such a write is.

    A send_message call is checked against the reply's message cap and the
    recipient's window by its runner, and stored ``pending`` in the step's
    transaction (``_commit_mail``, under ``BEGIN IMMEDIATE`` like a write),
    to go when the turn lands; the one that takes the reply's last message,
    or one refused past it, tells the model (``TurnState.messages_told``).

    ``ends_kept``: the step is the turn's last (``kept_end``, one of
    ``toolloop.KEPT_END_CODES``), its last tool row marked in the step's
    own commit, which is the turn's persistence barrier (``begin_persist``)
    and its landing: the mail the turn sent goes, what it carried is read,
    and the requests it targets are answered — with the kept end's
    stand-in — once nothing holds them (``mail.land_turn``, or the turn's
    own ``land``, which an automatic turn's charges its chain in)."""
    started = time.monotonic()
    number = turn.steps + 1
    runnable = list(calls[: tools.STEP_CALLS_MAX])
    writes = context.writes
    # A read after a write call in the step may be deferred: counted once it ran.
    held = [
        writes
        and call.name in tools.PICTURE_TOOL_NAMES
        and any(earlier.name in tools.WRITE_TOOL_NAMES for earlier in runnable[:index])
        for index, call in enumerate(runnable)
    ]
    # A relayed reply keeps every well-formed write among the step's first
    # STEP_CALLS_MAX as a proposal: its first told why, the rest briefly, an
    # identical repeat that it is proposed already; none but the first
    # counted by the guard.
    relayed = _proposing(context, calls)
    keys = [(call.name, tools.guard_key(call)) for call in calls]
    first_relayed = -1
    if True in relayed and not turn.relayed_refusals:
        first_relayed = relayed.index(True)
    again = [refused and index != first_relayed for index, refused in enumerate(relayed)]
    repeated, tripped = turn.count(runnable, held, again)
    if tripped:
        # A held call is judged by the count it would reach (``count``).
        hot = [
            call.name
            for call, waits in zip(runnable, held, strict=True)
            if turn.counts[(call.name, tools.guard_key(call))] + waits >= toolloop.GUARD_REPEATS
        ]
        raise toolloop.TurnEnded(
            toolloop.LOOP_GUARD,
            pictures=turn.pictures_exhausted if tools.VIEW_FILE in hot else None,
            changes=turn.changes_exhausted and any(name in tools.WRITE_TOOL_NAMES for name in hot),
            messages=turn.messages_sent >= context.messages_max and tools.SEND_MESSAGE in hot,
            repeated=(
                toolloop.REPEATED_MESSAGE
                if tools.SEND_MESSAGE in hot
                else toolloop.REPEATED_LISTING
                if all(name == tools.LIST_CHATS for name in hot)
                else toolloop.REPEATED_FILE_CALL
            ),
        )
    for index, call in enumerate(calls):
        await generation.append(
            {
                "type": "tool_call",
                "step": number,
                "index": index,
                "call_id": call.id,
                "name": call.name,
                "summary": tools.call_summary(call),
            }
        )
    stored = [call.stored() for call in calls]
    content = done.get("content") or ""
    trace = done.get("reasoning")
    # Never below the request's own reckoning: the next request's check
    # counts every picture at ``per_picture``, whatever the engine counted.
    # The step as the next request replays it: a write's content as its
    # stand-in, the whole call charged again only if the write fails. The
    # reply's ok writes replayed as sent (``raw_excess``) are reckoned as
    # their stand-ins too: what the next request falls back to if they don't
    # fit, so a write is never refused room its stand-in would have.
    left = toolloop.room_left(
        room,
        max(done.get("prompt_tokens") or 0, size) - raw_excess,
        toolloop.step_message(content, trace, toolloop.replayed_step(stored)),
    )
    marks = [
        toolloop.markers(
            number, limit, index < len(repeated) and repeated[index], writes=writes
        )
        for index in range(len(calls))
    ]
    tails = [toolloop.tail_of(marked) for marked in marks]
    # The changes left as the step begins: what its proposals may take.
    open_changes = context.changes_max - turn.changes - turn.proposals
    floors = [
        tools.proposal_floor(
            index == first_relayed,
            context.changes_max,
            exhausted=turn.changes_exhausted,
            last=sum(relayed[:index]) >= open_changes - 1,
            taken=sum(relayed[:index]) >= open_changes,
            path=tools.proposal_path(call),
        )
        if relayed[index]
        else tools.refusal_text(
            call.name,
            writes=writes,
            limit=context.changes_max,
            exhausted=turn.changes_exhausted,
        )
        for index, call in enumerate(calls)
    ]
    allocation = toolloop.Allocation(left, room, tails, floors)
    step_writes = tools.StepWrites(
        committed=turn.changes + turn.proposals, limit=context.changes_max
    )
    # The step's new proposals by what makes each the same, and the
    # repeats of one; whether one took the reply's last change.
    proposed_at: dict[tuple[str, str], int] = {}
    duplicates: set[int] = set()
    proposal_told = False
    step_messages = tools.StepMessages(
        committed=turn.messages_sent, limit=context.messages_max, keys=set(turn.sent_keys)
    )
    # Usage asked for and not given: a cut-off write or message can't be ruled out.
    unmeasured = writes and done.get("completion_tokens") is None
    # The step's writes the next request may replay as sent: in a relayed
    # reply every write is refused or proposed but one left for want of
    # room, so the set the replay takes (``toolloop.raw_calls``, newest
    # first) is known before any runs, and charged as it will be sent. A
    # write left for room drops out of it, which can only let older ones
    # in: their difference is charged then (``_RawCharge``).
    raw_charge = _RawCharge(
        [
            (index, stored[index])
            for index, call in enumerate(calls)
            if toolloop.RAW_ARGUMENTS
            and writes
            and context.relayed
            and call.name in tools.WRITE_TOOL_NAMES
        ]
    )
    results: list[tools.ToolResult] = []
    step_pictures = step_bytes = 0
    committed = _StepCommit()
    inserted: dict[int, mail.Inserted] = {}
    try:
        for index, call in enumerate(calls):
            tail = tails[index]
            viewing = context.pictures and call.name == tools.VIEW_FILE
            writing = writes and call.name in tools.WRITE_TOOL_NAMES
            messaging = writes and call.name == tools.SEND_MESSAGE
            listing = call.name == tools.LIST_CHATS
            if index >= tools.STEP_CALLS_MAX:
                result = toolloop.with_tail(tools.not_run_result(), tail)
            elif step_writes.changed and call.name in tools.PICTURE_TOOL_NAMES:
                result = toolloop.with_tail(tools.deferred_result(), tail)
            elif viewing and turn.pictures_exhausted:
                result = toolloop.with_tail(tools.used_up_result(turn.pictures_exhausted), tail)
            elif writing and turn.changes_exhausted:
                result = toolloop.with_tail(
                    tools.changes_exhausted_result(context.changes_max), tail
                )
            elif writing and unmeasured:
                result = toolloop.with_tail(tools.no_usage_result(), tail)
            elif relayed[index]:
                if keys[index] in turn.proposed or keys[index] in proposed_at:
                    kept = tools.relayed_result(duplicate=True)
                    duplicates.add(index)
                elif step_writes.left - len(proposed_at) <= 0:
                    kept = tools.changes_taken_result(context.changes_max)
                else:
                    kept = tools.relayed_result(
                        index == first_relayed, path=tools.proposal_path(call)
                    )
                    if step_writes.left - len(proposed_at) == 1:
                        note = tools.last_change_note(context.changes_max)
                        kept = dataclasses.replace(kept, content=f"{kept.content}\n{note}")
                        proposal_told = True
                    proposed_at[keys[index]] = index
                result = toolloop.with_tail(kept, tail)
            elif messaging and unmeasured:
                result = toolloop.with_tail(tools.no_usage_message_result(), tail)
            elif not allocation.runs(index, tail):
                result = toolloop.with_tail(_no_room(writing, messaging, listing), tail)
            else:
                extra: dict[str, Any] = {}
                if viewing:
                    extra["pictures"] = tools.PictureRoom(
                        tokens=allocation.picture_room(index),
                        per_picture=per_picture,
                        step_left=tools.STEP_PICTURES_MAX - step_pictures,
                        reply_left=tools.REPLY_PICTURES_MAX - turn.pictures - step_pictures,
                        bytes=sendgate.gate.max_image_bytes() - turn.image_bytes - step_bytes,
                    )
                result = await tools.run_call(
                    context,
                    call,
                    budget_tokens=allocation.budget(index),
                    max_chars=tools.RESULT_MAX_CHARS,
                    markers=marks[index],
                    writes=step_writes,
                    messages=step_messages,
                    **extra,
                )
                if result.content == tools.NO_ROOM_TEXT:
                    # run_call's own refusal of an over-budget result.
                    refused = (
                        _no_room(writing, messaging, listing)
                        if writing or messaging or listing
                        else result
                    )
                    result = toolloop.with_tail(refused, tail)
            if result.exhausted and turn.pictures_exhausted != tools.BYTE_ROOM:
                turn.pictures_exhausted = result.exhausted
            if result.written is not None:
                step_writes.record(result.written)
            if result.sent is not None:
                step_messages.record(result.sent)
            shown = result.shown
            charged = (
                len(shown.pages) * per_picture + tools.result_tokens(tools.PICTURES_LABEL)
                if shown
                else 0
            )
            proposed = result.outcome == f"error:{tools.RELAYED_READ_ONLY}"
            if proposed or (
                context.relayed and writing and not result.ok and result.outcome != "error:no_room"
            ):
                # Replayed raw within this reply while the budget lasts.
                raw = raw_charge.charged(index, proposed)
                charged += toolloop.refused_tokens(stored[index], proposed=proposed, raw=raw)
            else:
                if writing and not result.ok and result.outcome != "error:no_room":
                    charged += toolloop.unsaved_tokens(stored[index])
                allocation.take(raw_charge.dropped(index))
            allocation.spend(index, result.content, charged)
            if shown is not None:
                step_pictures += len(shown.pages)
                step_bytes += shown.bytes
            results.append(result)
        # What each new proposal names, read before the step's transaction.
        targets = {
            index: await _proposal_target(conn, context, calls[index])
            for index in sorted(proposed_at.values())
        }
        pictured = any(result.shown is not None for result in results)
        wrote = any(result.written is not None for result in results)
        mailed = any(result.sent is not None for result in results)
        # Generated before the belt: a version records the tool row that
        # wrote it, a message the step row whose call sent it.
        row_ids = [uuid4().hex for _ in calls]
        step_id = uuid4().hex
        if pictured or wrote or mailed:
            # The lock every file delete and every store write takes: no
            # delete commits between the re-check and the rows.
            await conn.execute("BEGIN IMMEDIATE")
            for index, result in enumerate(results):
                if result.shown is not None and not await _version_live(
                    conn, context.uid, result.shown.version_id
                ):
                    results[index] = toolloop.with_tail(
                        tools.gone_result(result.shown.label, tools.VIEW_FILE), tails[index]
                    )
            if wrote:
                committed = await _commit_writes(conn, context, turn, results, tails, row_ids)
            if mailed:
                inserted = await _commit_mail(conn, context, turn, results, tails, step_id, calls)
        step_row = message("assistant", content, trace, done.get("prompt_tokens"))
        step_row["id"] = step_id
        step_row["created_at"] = turn.stamp()
        step_row["tool_calls"] = stored
        step_row["tools_hash"], step_row["tools_est"] = stamp
        step_row["raw_write_excess"] = raw_excess
        tool_rows = []
        for index, (call, result) in enumerate(zip(calls, results, strict=True)):
            row = message("tool", result.content)
            row["id"] = row_ids[index]
            row["created_at"] = turn.stamp()
            row["tool_call_id"] = call.id
            row["tool_name"] = call.name
            row["tool_status"] = (
                "ok" if result.ok else "deferred" if result.outcome == "deferred" else "error"
            )
            row["tool_summary"] = result.summary
            row["change"] = committed.wire.get(index)
            target = targets.get(index)
            row["proposal"] = (
                {"id": row["id"], **target, "applied": None} if target is not None else None
            )
            row["proposal_duplicate"] = index in duplicates
            tool_rows.append(row)
        for row in (step_row, *tool_rows):
            await _insert_message(conn, generation.conversation_id, row)
        for index, target in targets.items():
            await conn.execute(
                "INSERT INTO file_proposals (message_id, owner_uid, path, reason, file_id)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    row_ids[index],
                    context.uid,
                    codec.seal(context.project_id, target["path"]),
                    target["reason"],
                    target["file_id"],
                ),
            )
        for row, result in zip(tool_rows, results, strict=True):
            if result.shown is not None:
                await _insert_pictures(
                    conn, context.uid, row["id"], result.shown, per_picture, context.project_id
                )
        if ends_kept:
            # With the rows: no sweep ever finds the kept turn unmarked. The
            # commit is its persistence barrier: a Stop after it is refused,
            # so the mark never lands on a turn being taken back.
            await conn.execute(
                "UPDATE messages SET turn_end = ? WHERE id = ?",
                (kept_end, tool_rows[-1]["id"]),
            )
            if land is not None:
                await land(conn)
            else:
                await mail.land_turn(
                    conn,
                    generation.conversation_id,
                    context.turn_id or "",
                    targets=context.targets,
                )
            generation.begin_persist()
        await conn.commit()
    except BaseException:
        # A step half-stored when a cancel or a failure lands leaves nothing.
        if conn.in_transaction:
            with contextlib.suppress(Exception):
                await conn.rollback()
        raise
    finally:
        await _release_placed(conn, context, step_writes.placed)
    turn.steps = number
    turn.last_row = tool_rows[-1]["id"]
    turn.used_ids.update(call.id for call in calls)
    turn.read = turn.read or any(
        call.name not in tools.WRITE_TOOL_NAMES and call.name != tools.SEND_MESSAGE
        for call in calls
    )
    turn.measured = done.get("prompt_tokens")
    # The guard's corrections, by the results as stored (the belt's included).
    turn.settle(runnable, [result.outcome for result in results], held)
    kept = [result.shown for result in results if result.shown is not None]
    turn.pictures += sum(len(shown.pages) for shown in kept)
    turn.image_bytes += sum(shown.bytes for shown in kept)
    if wrote:
        turn.changes += committed.changes
        if committed.changes:
            # An open file view follows the writes as each step commits them.
            feed.files_changed(context.uid, context.project_id)
        for entry_id, base in committed.bases.items():
            turn.bases.setdefault(entry_id, base)
    turn.proposals += len(targets)
    if (wrote or targets) and turn.changes + turn.proposals >= context.changes_max:
        turn.changes_exhausted = True
    # Only once used up: a none-left result whose earlier calls were refused
    # asked for a retry instead.
    told = (
        committed.told
        or proposal_told
        or any(result.outcome in tools.WRITES_STOPPED for result in results)
    )
    if turn.changes_exhausted and told:
        turn.changes_told = True
    turn.messages_sent += len(inserted)
    if (inserted and turn.messages_sent >= context.messages_max) or any(
        result.outcome == "error:messages_used_up" for result in results
    ):
        turn.messages_told = True
    turn.proposal_counts.update(keys[index] for index, proposing in enumerate(relayed) if proposing)
    turn.relayed_refusals += sum(
        result.outcome == f"error:{tools.RELAYED_READ_ONLY}" for result in results
    )
    turn.proposed.update(keys[index] for index in targets)
    pieces = await _mail_pieces(conn, [piece.id for piece in inserted.values()])
    for index, row in enumerate(tool_rows):
        result = results[index]
        if index in inserted and result.sent is not None:
            turn.sent_keys.add(result.sent.key)
        piece = pieces.get(inserted[index].id) if index in inserted else None
        row["sent"] = mail.wire(piece) if piece is not None else None
    if kept:
        linked = await _pictures_of(conn, [row["id"] for row in tool_rows])
        for row in tool_rows:
            row["attachments"] = attachments.rows_out(linked.get(row["id"], []))
    for row in (step_row, *tool_rows):
        holder.setdefault("step_messages", []).append(_wire_row(row))
    for index, (call, row, result) in enumerate(zip(calls, tool_rows, results, strict=True)):
        event: dict[str, Any] = {
            "type": "tool_result",
            "step": number,
            "call_id": call.id,
            "row_id": row["id"],
            "ok": result.ok,
            "summary": result.summary,
        }
        change = committed.wire.get(index)
        if change is not None:
            # The file and the kind of version only: never content, never a path.
            event["change"] = {"file_id": change["file_id"], "action": change["action"]}
        if row["sent"] is not None:
            event["sent"] = row["sent"]
        if row["proposal"] is not None:
            event["proposal"] = row["proposal"]
        elif row["proposal_duplicate"]:
            event["proposal"] = None
            event["proposal_duplicate"] = True
        if result.outcome == "deferred":
            event["deferred"] = True
        await generation.append(event)
    logger.info(
        "tool step conversation=%s turn=%s step=%d calls=%d names=%s outcomes=%s"
        " result_chars=%d pictures=%d changes=%d messages=%d duration_ms=%d",
        generation.conversation_id,
        generation.turn_id,
        number,
        len(calls),
        ",".join(tools.log_name(call.name) for call in calls),
        ",".join(result.outcome for result in results),
        sum(len(result.content) for result in results),
        sum(len(shown.pages) for shown in kept),
        committed.changes,
        len(inserted),
        int((time.monotonic() - started) * 1000),
    )


def _proposing(context: tools.ToolContext, calls: Sequence[upstream.StepCall]) -> list[bool]:
    """Per call, whether a relayed reply keeps it as a proposal (or finds
    it proposed already): a well-formed write among the step's first
    ``tools.STEP_CALLS_MAX``."""
    return [
        index < tools.STEP_CALLS_MAX
        and context.writes
        and context.relayed
        and tools.proposable(call) is not None
        for index, call in enumerate(calls)
    ]


class _RawCharge:
    """A step's refused writes as the next request replays them: ``planned``
    (index and stored call, in call order), of which ``toolloop.raw_calls``
    takes the newest within the budget raw. ``charged`` says whether one
    is charged raw, and records it; ``dropped`` takes an index that turned
    out not to be a refused write out of the set, and returns the tokens
    the older ones charged as stand-ins now owe as raw."""

    def __init__(self, planned: Sequence[tuple[int, Mapping[str, Any]]]) -> None:
        self.planned = list(planned)
        self.raw = toolloop.raw_calls(self.planned, toolloop.PROPOSAL_RAW_BUDGET)
        self.stand_ins: dict[int, bool] = {}

    def charged(self, index: int, proposed: bool) -> bool:
        raw = index in self.raw
        if not raw:
            self.stand_ins[index] = proposed
        return raw

    def dropped(self, index: int) -> int:
        if not any(planned == index for planned, _ in self.planned):
            return 0
        self.planned = [(i, call) for i, call in self.planned if i != index]
        self.raw = toolloop.raw_calls(self.planned, toolloop.PROPOSAL_RAW_BUDGET)
        owed = 0
        for i, call in self.planned:
            if i in self.raw and i in self.stand_ins:
                proposed = self.stand_ins.pop(i)
                owed += toolloop.refused_tokens(call, proposed=proposed, raw=True)
                owed -= toolloop.refused_tokens(call, proposed=proposed, raw=False)
        return owed


def _holds_proposal(
    context: tools.ToolContext,
    turn: toolloop.TurnState,
    done: Mapping[str, Any],
    proposing: Sequence[bool],
) -> bool:
    """Whether the reply holds a proposal once this step is stored: one kept
    already (``turn.proposals > 0``), or one this step keeps. A write
    answered for want of usage or of changes left proposes nothing, so a
    repeat of only those is no repeated proposal (``_run_step``'s rule)."""
    if turn.proposals > 0:
        return True
    return (
        any(proposing)
        and not turn.changes_exhausted
        and done.get("completion_tokens") is not None
        and context.changes_max - turn.changes > 0
    )


def _no_room(writing: bool, messaging: bool, listing: bool = False) -> tools.ToolResult:
    """A call left unrun for want of room, worded by what it would have done."""
    if writing:
        return tools.no_room_write_result()
    if messaging:
        return tools.no_room_message_result()
    return tools.no_room_list_result() if listing else tools.no_room_result()


async def _commit_mail(
    conn: aiosqlite.Connection,
    context: tools.ToolContext,
    turn: toolloop.TurnState,
    results: list[tools.ToolResult],
    tails: Sequence[str],
    step_id: str,
    calls: Sequence[upstream.StepCall],
) -> dict[int, mail.Inserted]:
    """The step's sends, in its transaction after the writes, in call order:
    each stored ``pending`` (``mail.insert_pending``: the recipient
    re-checked in the project, the number handed out, the titles
    snapshotted; a request recorded against the turn's targets), then its
    result finished with that number — the one that takes the reply's last
    message saying so. A recipient deleted since the call gets nothing and
    its result says so; the step and the turn go on. By call index, what
    was stored."""
    out: dict[int, mail.Inserted] = {}
    stored = turn.messages_sent
    for index, result in enumerate(results):
        sent = result.sent
        if sent is None:
            continue
        draft = result.content[: len(result.content) - len(tails[index])]
        try:
            inserted = await mail.insert_pending(
                conn,
                owner_uid=context.uid,
                sender_id=context.conversation_id or "",
                recipient_id=sent.recipient.id,
                text=sent.text,
                kind=mail.REQUEST if sent.asked else mail.NOTE,
                targets=context.targets,
                sender_turn_id=context.turn_id or "",
                sender_message_id=step_id,
                call_id=calls[index].id,
            )
        except LookupError:
            # The sender itself is gone: the step's own rows fail on it next.
            inserted = None
        if inserted is None:
            text, summary = tools.sent_result(sent, deleted=True)
            results[index] = dataclasses.replace(
                result,
                content=text + tails[index],
                ok=False,
                summary=summary,
                outcome="error:chat_deleted",
                sent=None,
            )
            continue
        stored += 1
        last = stored >= context.messages_max
        number = inserted.number
        text, summary = tools.sent_result(sent, inserted.recipient, number=number, last=last)
        if len(text) > len(draft) or tools.result_tokens(text) > tools.result_tokens(draft):
            # Renamed longer since the call: named as the call found it.
            text, summary = tools.sent_result(sent, number=number, last=last)
        results[index] = dataclasses.replace(result, content=text + tails[index], summary=summary)
        out[index] = inserted
    return out


async def _mail_pieces(conn: aiosqlite.Connection, ids: Sequence[str]) -> dict[str, mail.Piece]:
    if not ids:
        return {}
    cursor = await conn.execute(
        f"SELECT * FROM mail WHERE id IN ({','.join('?' * len(ids))})", tuple(ids)
    )
    return {row["id"]: mail.Piece.from_row(row) for row in await cursor.fetchall()}


@dataclass
class _StepCommit:
    """What a step's writes stored: the changes they took (a version each,
    a folder each), each file's version from before the turn first wrote it
    — new to the turn in this step — by call index, the version each made
    as the wire's ``change``, and whether one took the reply's last change
    and so carries its note (``told``)."""

    changes: int = 0
    bases: dict[str, str | None] = field(default_factory=dict)
    wire: dict[int, dict[str, Any]] = field(default_factory=dict)
    told: bool = False


class _Refused(Exception):
    """A write the belt couldn't store: its result instead."""

    def __init__(self, result: tools.ToolResult) -> None:
        super().__init__(result.outcome)
        self.result = result


@dataclass
class _Stored:
    entry_id: str
    version_id: str | None
    number: int
    parent: str | None
    parent_number: int | None
    base: str | None
    path: str
    folders: list[str]


async def _commit_writes(
    conn: aiosqlite.Connection,
    context: tools.ToolContext,
    turn: toolloop.TurnState,
    results: list[tools.ToolResult],
    tails: Sequence[str],
    row_ids: Sequence[str],
) -> _StepCommit:
    """The belt, in the step's transaction, over each write result in call
    order (each in a savepoint, so a refused one leaves no folder, entry or
    blob row): the project live; an existing file still a live file whose
    latest is the version the call read (or the one an earlier call in the
    step just stored) — else ``changed``, and so is every later call chained
    on it; a ``write_file`` stacking on a latest that moved only while that
    is text in the same encoding and byte order (line endings may differ: it
    replaces the whole content); a new file re-resolved from the deepest
    folder that existed by id (a folder renamed meanwhile is followed), its
    missing folders found or made (``created_turn_id``), its name still free.
    Then the blob (``choose_blob``: the quota; a dedup onto the person's
    own), the version with its provenance and ``turn_base_version_id``, the
    activity, and the result's text finished with the number and the path
    as it is now — and, on the write that takes the reply's last change,
    ``tools.last_change_note`` (``told``). A refusal replaces the result."""
    out = _StepCommit()
    now = _now()
    cursor = await conn.execute(
        "SELECT 1 FROM projects WHERE id = ? AND owner_uid = ?", (context.project_id, context.uid)
    )
    project_live = await cursor.fetchone() is not None
    inserted: dict[tuple[Any, ...], tuple[str, int]] = {}
    created: dict[tuple[Any, ...], str] = {}
    broken: set[tuple[Any, ...]] = set()
    for index, result in enumerate(results):
        written = result.written
        if written is None:
            continue
        refusal: tools.ToolResult | None = None
        stored: _Stored | None = None
        if not project_live:
            refusal = tools.commit_refusal("gone", written)
        else:
            await conn.execute("SAVEPOINT tool_write")
            try:
                stored = await _store_write(
                    conn, context, turn, written, row_ids[index], now,
                    inserted=inserted, created=created, broken=broken, bases=out.bases,
                )
            except _Refused as refused:
                await conn.execute("ROLLBACK TO tool_write")
                refusal = refused.result
            await conn.execute("RELEASE tool_write")
        if refusal is not None or stored is None:
            broken.add(written.key)
            results[index] = toolloop.with_tail(
                refusal or tools.commit_refusal("gone", written), tails[index]
            )
            continue
        took = 0 if stored.version_id is None else 1 + len(stored.folders)
        spent = turn.changes + out.changes
        note = ""
        if spent < context.changes_max <= spent + took:
            note = "\n" + tools.last_change_note(context.changes_max)
            out.told = True
        draft = result.content[: len(result.content) - len(tails[index])]
        text, summary = tools.written_result(
            written,
            path=stored.path,
            number=stored.number,
            parent_number=stored.parent_number,
            folders=stored.folders,
        )
        text += note
        if len(text) > len(draft) or tools.result_tokens(text) > tools.result_tokens(draft):
            # A path renamed longer meanwhile: named as the call read it.
            text, summary = tools.written_result(
                written,
                path=written.path,
                number=stored.number,
                parent_number=stored.parent_number,
                folders=tools.new_folders(written),
            )
            text += note
        results[index] = dataclasses.replace(result, content=text + tails[index], summary=summary)
        if stored.version_id is None:
            continue
        out.changes += took
        out.wire[index] = {
            "file_id": stored.entry_id,
            "path": stored.path,
            "version_id": stored.version_id,
            "number": stored.number,
            "parent_version_id": stored.parent,
            "turn_base_version_id": stored.base,
            "action": written.action,
            "latest_number": stored.number,
            "gone": False,
            "version_gone": False,
            "undone": False,
        }
    return out


async def _store_write(
    conn: aiosqlite.Connection,
    context: tools.ToolContext,
    turn: toolloop.TurnState,
    written: tools.Written,
    message_id: str,
    now: str,
    *,
    inserted: dict[tuple[Any, ...], tuple[str, int]],
    created: dict[tuple[Any, ...], str],
    broken: set[tuple[Any, ...]],
    bases: dict[str, str | None],
    applied_from: str | None = None,
) -> _Stored:
    key = written.key
    if written.chained and (key in broken or key not in inserted):
        raise _Refused(tools.commit_refusal("changed", written, chained=True))
    project_id, uid = context.project_id, context.uid
    if written.noop:
        entry_id = written.entry_id or created[key]
        path = await filestore.entry_path(conn, project_id, entry_id) or written.path
        return _Stored(entry_id, None, inserted[key][1], None, None, None, path, [])
    folders: list[str] = []
    parent: aiosqlite.Row | None = None
    entry_id = written.entry_id or created.get(key)
    if entry_id is not None:
        cursor = await conn.execute(
            "SELECT kind FROM project_entries WHERE id = ? AND project_id = ? AND owner_uid = ?",
            (entry_id, project_id, uid),
        )
        entry = await cursor.fetchone()
        parent = await filestore.latest_version_row(conn, entry_id) if entry else None
        if entry is None or entry["kind"] != "file" or parent is None:
            raise _Refused(tools.commit_refusal("gone", written))
        expected = inserted[key][0] if written.chained else written.base_version_id
        if parent["id"] != expected:
            if parent["reader"] != "text":
                kind = tools.reader_kind(parent["reader"])
                raise _Refused(tools.commit_refusal("changed", written, kind=kind))
            if written.tool != tools.WRITE_FILE or not await _same_layout(
                context.data_dir, parent, written, project_id
            ):
                raise _Refused(tools.commit_refusal("changed", written, number=parent["number"]))
    else:
        try:
            folder, folders = await filestore.make_folders(
                conn,
                project_id=project_id,
                uid=uid,
                parent_id=written.parent_id,
                missing=written.missing,
                now=now,
                created_turn_id=context.turn_id,
            )
            entry_id = await filestore.insert_entry(
                conn,
                project_id=project_id,
                uid=uid,
                parent_id=folder,
                name=written.name,
                key=written.name_key,
                kind="file",
                now=now,
                created_turn_id=context.turn_id,
            )
        except filestore.StoreRefused as refused:
            raise _Refused(_store_refusal(refused, written)) from None
    assert written.blob_id is not None and written.sha256 is not None
    try:
        blob_id, _ = await filestore.choose_blob(
            conn,
            context.data_dir,
            uid=uid,
            blob_id=written.blob_id,
            sha256=written.sha256,
            size=written.size,
            quota=context.quota,
            now=now,
            project_id=project_id,
        )
        if entry_id in bases:
            base = bases[entry_id]
        elif entry_id in turn.bases:
            base = turn.bases[entry_id]
        else:
            base = parent["id"] if parent is not None else None
        version_id, number = await filestore.insert_version(
            conn,
            project_id=project_id,
            uid=uid,
            entry_id=entry_id,
            blob_id=blob_id,
            size=written.size,
            action=written.action,
            reader=filestore.Reader(
                "text", None, "Text", text_encoding=written.encoding,
                text_chars=written.text_chars,
            ),
            now=now,
            conversation_id=context.conversation_id,
            turn_id=context.turn_id,
            message_id=message_id,
            parent_version_id=parent["id"] if parent is not None else None,
            turn_base_version_id=base,
            applied_from_message_id=applied_from,
        )
    except filestore.StoreRefused as refused:
        raise _Refused(_store_refusal(refused, written)) from None
    await filestore.bump_activity(conn, project_id, [entry_id, *folders], now)
    inserted[key] = (version_id, number)
    if written.entry_id is None:
        created[key] = entry_id
    if entry_id not in turn.bases:
        bases.setdefault(entry_id, base)
    path = await filestore.entry_path(conn, project_id, entry_id) or written.path
    folder_paths = [
        f"{await filestore.entry_path(conn, project_id, folder_id) or ''}/" for folder_id in folders
    ]
    return _Stored(
        entry_id,
        version_id,
        number,
        parent["id"] if parent is not None else None,
        parent["number"] if parent is not None else None,
        base,
        path,
        folder_paths,
    )


@dataclass(frozen=True)
class Applied:
    """A proposal's write as ``store_applied`` stored it: the file, the
    version and its number."""

    entry_id: str
    version_id: str
    number: int


async def store_applied(
    conn: aiosqlite.Connection,
    context: tools.ToolContext,
    written: tools.Written,
    *,
    message_id: str,
) -> Applied | tools.ToolResult:
    """A proposal's write (``run_call``'s, ``written``), inside the caller's
    ``BEGIN IMMEDIATE``: stored by the step commit's own belt
    (``_store_write``) under its reply's turn (``context.turn_id``) and tool
    row (``message_id``), so the reply's Undo takes it back, with
    ``applied_from_message_id`` set — it never marks the Files tab — and
    charged to no change limit; the file's turn base is the one the reply's
    earlier applied writes of it recorded. A refusal is its tool result;
    nothing is left of it."""
    turn = toolloop.TurnState()
    async with conn.execute(
        "SELECT entry_id, turn_base_version_id FROM project_file_versions"
        " WHERE owner_uid = ? AND turn_id = ? AND message_id IS NOT NULL"
        " AND entry_id IS NOT NULL AND undone_at IS NULL ORDER BY number",
        (context.uid, context.turn_id),
    ) as cursor:
        for row in await cursor.fetchall():
            turn.bases.setdefault(row["entry_id"], row["turn_base_version_id"])
    await conn.execute("SAVEPOINT applied_write")
    try:
        stored = await _store_write(
            conn, context, turn, written, message_id, _now(),
            inserted={}, created={}, broken=set(), bases={}, applied_from=message_id,
        )
    except _Refused as refused:
        await conn.execute("ROLLBACK TO applied_write")
        await conn.execute("RELEASE applied_write")
        return refused.result
    await conn.execute("RELEASE applied_write")
    assert stored.version_id is not None
    return Applied(stored.entry_id, stored.version_id, stored.number)


def _store_refusal(refused: filestore.StoreRefused, written: tools.Written) -> tools.ToolResult:
    """A store refusal as the write's result."""
    facts = refused.facts
    if refused.code == "quota":
        return tools.commit_refusal("quota", written, used=facts["used"], quota=facts["quota"])
    if refused.code == "too_many_entries":
        scope = "project" if facts.get("scope") == "project" else "entries"
        return tools.commit_refusal("too_many", written, scope=scope)
    if refused.code == "too_many_versions":
        scope = "file" if facts.get("scope") == "file" else "person"
        return tools.commit_refusal("too_many", written, scope=scope)
    if refused.code == "name_taken":
        return tools.commit_refusal("appeared", written, name=written.name)
    if refused.code == "kind_conflict":
        return tools.commit_refusal("appeared", written, name=facts.get("name") or written.name)
    if refused.code == "too_deep":
        return tools.commit_refusal("too_deep", written)
    return tools.commit_refusal("folder_gone", written)


async def _same_layout(
    data_dir: Path, latest: Mapping[str, Any], written: tools.Written, project_id: str
) -> bool:
    """Whether a latest that moved under a ``write_file`` is stored as the
    write was encoded: the same encoding and — read from its first bytes, for
    UTF-16 and UTF-32 — the same BOM byte order."""
    encoding = latest["text_encoding"] or "utf-8"
    if encoding != written.encoding:
        return False
    if encoding not in ("utf-16", "utf-32"):
        return True

    def head() -> bytes:
        with filestore.open_blob(filestore.blob_path(data_dir, latest["blob_id"]), project_id) as f:
            return f.read(4)

    try:
        return filestore.byte_order(await asyncio.to_thread(head), encoding) == written.order
    except OSError:
        return False


async def _release_placed(
    conn: aiosqlite.Connection, context: tools.ToolContext, placed: Sequence[str]
) -> None:
    """After a step's commit or rollback: the blobs its writes placed that no
    row names (a dedup, a refusal, a result run_call replaced, a rollback)
    unlinked, then every one of them released from ``store_live``."""
    try:
        for blob_id in placed:
            await filestore.drop_if_rowless(conn, context.data_dir, blob_id)
    finally:
        live = tools.live_blobs(context)
        if live is not None:
            live.difference_update(placed)


async def _version_live(conn: aiosqlite.Connection, uid: str, version_id: str) -> bool:
    """The claim belt's predicate: the version visible and its file live."""
    cursor = await conn.execute(
        "SELECT 1 FROM project_file_versions WHERE id = ? AND owner_uid = ?"
        " AND hidden_at IS NULL AND entry_id IS NOT NULL",
        (version_id, uid),
    )
    return await cursor.fetchone() is not None


async def _insert_pictures(
    conn: aiosqlite.Connection,
    uid: str,
    message_id: str,
    shown: tools.Shown,
    per_picture: int,
    project_id: str,
) -> None:
    """A view_file call's pictures as attachment rows on its tool row, in
    the attach route's shapes: an image row for an image; for a PDF, a
    document row and a row per page shown under its real number. Each
    references the version and its copy size, and owns no bytes. A PDF's
    page count, when the render learned it, settles the owner's versions
    of those bytes that never had one."""
    now = attachments.now_iso()
    insert = (
        "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
        " stored_path, token_estimate, created_at, source_id, page, version_id, copy_dim,"
        " origin, sealed_for) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    origin = attachments.TOOL_ORIGIN
    sealed_for = filestore.sealing(project_id)

    def seal(name: str) -> str:
        return codec.seal(project_id, name)

    if shown.reader == "image":
        page = shown.pages[0]
        await conn.execute(
            insert,
            (
                filestore.new_id(), message_id, uid, "image", seal(shown.label), page.mime,
                page.size, per_picture, now, None, None, shown.version_id, shown.dim, origin,
                sealed_for,
            ),
        )
        return
    document = filestore.new_id()
    last = PurePosixPath(shown.label).name or shown.label
    stem = last[:-4] if last.lower().endswith(".pdf") else last
    await conn.execute(
        insert,
        (
            document, message_id, uid, "document", seal(shown.label), "application/pdf",
            shown.file_size, len(shown.pages) * per_picture, now, None, None,
            shown.version_id, shown.dim, origin, sealed_for,
        ),
    )
    await conn.executemany(
        insert,
        [
            (
                filestore.new_id(), message_id, uid, "image",
                seal(f"{stem} p{page.number}{page.suffix}"), page.mime, page.size, per_picture,
                now, document, page.number, shown.version_id, shown.dim, origin, sealed_for,
            )
            for page in shown.pages
        ],
    )
    if shown.total is not None:
        await conn.execute(
            "UPDATE project_file_versions SET pdf_pages = ? WHERE owner_uid = ?"
            " AND blob_id = ? AND reader = 'pdf' AND pdf_pages IS NULL",
            (shown.total, uid, shown.blob_id),
        )


async def _pictures_of(
    conn: aiosqlite.Connection, message_ids: Sequence[str]
) -> dict[str, list[aiosqlite.Row]]:
    """The attachment rows of these tool rows, grouped, in stored order."""
    placeholders = ",".join("?" * len(message_ids))
    cursor = await conn.execute(
        f"SELECT {attachments.ATTACHMENT_ROW}{attachments.LATEST_COLS} FROM attachments a"
        f"{attachments.VERSION_JOIN}{attachments.LATEST_JOIN}"
        f" WHERE a.message_id IN ({placeholders}) ORDER BY a.created_at, a.rowid",
        tuple(message_ids),
    )
    grouped: dict[str, list[aiosqlite.Row]] = {}
    for row in await cursor.fetchall():
        grouped.setdefault(row["message_id"], []).append(row)
    return grouped


def _wire_row(message: Mapping[str, Any]) -> dict[str, Any]:
    """A row the send wrote, as the buffered body carries it: the detail's
    shape (a tool row clipped, a write call's arguments clipped), without
    the stamps."""
    out = {
        key: value
        for key, value in message.items()
        if key not in ("tools_hash", "tools_est", "raw_write_excess")
    }
    if out["role"] == "tool":
        text = str(out["content"])
        out["content"] = text[: tools.TOOL_PREVIEW_CHARS]
        out["content_chars"] = len(text)
    out["tool_calls"] = _wire_calls(out.get("tool_calls"))
    return out


def _upstream_failure(
    err: upstream.UpstreamUnreachable | upstream.UpstreamRejected,
) -> dict[str, Any]:
    """The ``error`` event's failure fields for an upstream exception —
    shared by the send and the compaction so both speak one vocabulary.
    ``detail`` is generic (no upstream body text is relayed); ``code`` is
    the gateway's reason token when a rejection carried one. M4 splits the
    timeouts by what they prove: a connect timeout stays
    ``upstream_unreachable`` (the host never answered), a read timeout is
    ``upstream_timeout`` — the model was reached, so the client must not
    flip availability or tell the user to start it. An error frame inside
    an opened stream (``UpstreamStreamFailed``) is ``upstream_failed``: the
    part already written is not a whole reply, so the send fails."""
    if isinstance(err, upstream.UpstreamStreamFailed):
        return {
            "error": "upstream_failed",
            "status": err.status,
            "code": err.code,
            "detail": "the model stopped with an error partway through its reply",
        }
    if isinstance(err, upstream.UpstreamRejected):
        return {
            "error": "upstream_rejected",
            "status": err.status,
            "code": err.code,
            "detail": f"upstream rejected ({err.status})",
        }
    if isinstance(err, upstream.UpstreamTimeout) and not err.connect:
        return {
            "error": "upstream_timeout",
            "status": None,
            "code": None,
            "detail": "the model was reached but did not answer in time",
        }
    detail = (
        "timed out connecting to the endpoint"
        if isinstance(err, upstream.UpstreamTimeout)
        else "endpoint unreachable"
    )
    return {"error": "upstream_unreachable", "status": None, "code": None, "detail": detail}


def _iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


async def _context_out(
    conn: aiosqlite.Connection,
    conversation: aiosqlite.Row,
    settings_row: aiosqlite.Row,
    message_rows: Sequence[aiosqlite.Row],
    summary: tuple[str, str] | None,
    data_dir: Path,
    *,
    usage: bool,
    omit_turn: str | None = None,
) -> dict[str, Any]:
    """The detail's ``context`` (M4, the meter's input): the row's window and
    caps, ``measured`` — the latest assistant reply's ``prompt_tokens``, the
    engine's own count of THAT request's prompt — and ``added_estimate``, the
    ``est_prompt_tokens`` of what the next payload carries beyond it. With a
    measurement that is the latest reply's own text (its content, plus its
    trace when the row replays — a reply's tokens are not in its own
    ``prompt_tokens``); ``source`` is ``"usage"``. Without one — no reply yet,
    a pre-M4 row, an endpoint whose usage never arrives, OR a compaction
    written after the reply (the payload shrank; the count describes a
    payload that will not be sent again) — ``measured`` is null, the estimate
    covers the WHOLE would-be payload (system message with any summary
    block, kept turns, replayed traces, images at the model's picture cost
    and text attachments at their stored one — no attachment file is read),
    and ``source`` is ``"estimate"``. ``measured`` is adjusted to the tools
    the next request carries (``_measured_prompt_tokens``), and the tools
    block is reckoned into the estimate, as the send reckons it (``usage``:
    the endpoint's ``send_include_usage``, which the write tools need). The
    picture cost is ``attachments.picture_cost`` of the row, wherever it
    counts. ``waiting_mail_estimate`` is what the mail waiting for the chat
    would add to its next turn (``mail.rendered_tokens``), 0 when none —
    apart from ``added_estimate``, which never counts it."""
    config = reasoning.config_from_row(settings_row)
    offered = tools.offered(conversation, settings_row, usage=usage)
    flatten = offered is None
    picture_tokens = attachments.picture_cost(settings_row)
    # The would-be payload, reckoned exactly as the send gate reckons it
    # (upstream.prompt_size, M5.2): the measured prefix plus the estimate of
    # the latest reply and anything after it, or the whole-payload estimate.
    layout = Layout()
    payload, _, image_bytes = await _assemble_history(
        conn,
        conversation["id"],
        data_dir,
        vision=bool(settings_row["vision"]),
        system_prompt=fork.system_prompt(conversation),
        resend_reasoning=config.resend_reasoning,
        summary=summary,
        estimate_only=True,
        omit_turn=omit_turn,
        flatten_tools=flatten,
        layout=layout,
        picture_tokens=picture_tokens,
        pictures=tools.pictures_offered(conversation, settings_row),
        writes=tools.writes_offered(conversation, settings_row, usage=usage),
    )
    measured = _measured_prompt_tokens(
        conversation,
        message_rows,
        summary,
        offered=offered,
        resend_reasoning=config.resend_reasoning,
        flatten=flatten,
        flat_turns=layout.flat_turns,
    )
    size = upstream.prompt_size(
        payload,
        measured,
        tools.reckoned_tokens(offered),
        layout.tail_tokens,
        picture_tokens=picture_tokens,
    )
    added = size - (measured or 0)
    return {
        "context_length": int(settings_row["context_length"]),
        "max_output_tokens": int(settings_row["max_output_tokens"]),
        "reserved": _reserved(settings_row),
        "measured": measured,
        "added_estimate": added,
        "source": "usage" if measured is not None else "estimate",
        # M8.10: the stored bytes of the images a send would carry, against
        # the most the send gate admits — the composer warns past it.
        "image_bytes": image_bytes,
        "max_image_bytes": sendgate.gate.max_image_bytes(),
        "waiting_mail_estimate": mail.rendered_tokens(await mail.waiting(conn, conversation["id"])),
    }


async def _still_answering(
    conn: aiosqlite.Connection, conversation_id: str, plan: mail.Plan, *, unheld: bool = False
) -> bool:
    """Whether each request ``plan`` answers without carrying it — one this
    chat took up, whose arrived answers the turn carries — still waits on
    this chat, read in the start row's insert transaction (its INSERT holds
    the write lock); ``unheld`` (an automatic turn's): and not given up."""
    ids = [piece.id for piece in plan.targets if piece.state == mail.READ]
    if not ids:
        return True
    cursor = await conn.execute(
        f"SELECT COUNT(*) AS n FROM mail WHERE id IN ({','.join('?' * len(ids))})"
        " AND recipient_id = ? AND kind = 'request' AND state = 'read'"
        + (" AND hold IS NULL" if unheld else ""),
        (*ids, conversation_id),
    )
    row = await cursor.fetchone()
    return row is not None and int(row["n"]) == len(ids)


async def _mail_fit(
    conn: aiosqlite.Connection,
    uid: str,
    data_dir: Path,
    turn_id: str,
    recipient_id: str,
    pieces: Sequence[mail.Piece],
) -> tools.MailFit:
    """Whether a message fits its recipient's next turn (``pieces``: the
    step's sends to it so far, then the message): the recipient's size as
    its meter reckons it, without the mail waiting for it (``_context_out``;
    estimate-only, no file read), plus everything waiting for it, what this
    turn already sent it and ``pieces`` as its next turn would render them
    (``mail.rendered_tokens``, conservative: a refusal must be true), plus a
    normal next turn's allowance, within its room. A recipient with no model
    row can't be measured and is let through (the note waits for its
    model)."""
    cursor = await conn.execute(
        "SELECT * FROM conversations WHERE id = ? AND user_uid = ?", (recipient_id, uid)
    )
    recipient = await cursor.fetchone()
    new = await asyncio.to_thread(mail.rendered_tokens, pieces[-1:])
    if recipient is None:
        return tools.MailFit(True, new, 0)
    cursor = await conn.execute(
        "SELECT * FROM model_settings WHERE endpoint_id = ? AND model = ?",
        (recipient["endpoint_id"], recipient["model"]),
    )
    settings_row = await cursor.fetchone()
    if settings_row is None:
        return tools.MailFit(True, new, 0)
    cursor = await conn.execute(
        f"SELECT {_METER_COLUMNS} FROM messages WHERE conversation_id = ?"
        " ORDER BY created_at, rowid",
        (recipient_id,),
    )
    message_rows = await cursor.fetchall()
    context = await _context_out(
        conn,
        recipient,
        settings_row,
        message_rows,
        _active_summary(recipient, message_rows),
        data_dir,
        usage=await _usage_on(conn, recipient["endpoint_id"]),
    )
    base = (context["measured"] or 0) + context["added_estimate"]
    room = context["context_length"] - context["reserved"]
    cursor = await conn.execute(
        "SELECT * FROM mail WHERE sender_turn_id = ? AND recipient_id = ? AND state = 'pending'"
        " ORDER BY number",
        (turn_id, recipient_id),
    )
    sending = [mail.Piece.from_row(row) for row in await cursor.fetchall()]
    before = [*await mail.waiting(conn, recipient_id), *sending, *pieces[:-1]]
    # One render for both sizes, off the event loop (``run_tokens``: each
    # leading run's ``rendered_tokens``).
    runs = await asyncio.to_thread(mail.run_tokens, [*before, *pieces[-1:]])
    before_tokens = runs[len(before) - 1] if before else 0
    left = room - base - compaction.NEXT_TURN_ALLOWANCE_TOKENS - before_tokens
    fits = base + (runs[-1] if runs else 0) + compaction.NEXT_TURN_ALLOWANCE_TOKENS <= room
    return tools.MailFit(fits, new, max(0, left))


# What the meter and the gates read of each row: the adjust rule needs the
# stamps, the turn and the step traces' length, the compaction cutoff how a
# turn ended — never the text.
_METER_COLUMNS = (
    "id, role, prompt_tokens, raw_write_excess, created_at, turn_id, tools_hash, tools_est,"
    " tool_name, turn_end,"
    " CASE WHEN typeof(reasoning) = 'text' THEN length(reasoning) END AS reasoning_chars,"
    " CASE WHEN typeof(reasoning) = 'blob' THEN reasoning END AS reasoning_sealed,"
    " tool_calls IS NOT NULL AS has_calls"
)


def _trace_chars(row: Mapping[str, Any]) -> int:
    chars = _row_field(row, "reasoning_chars")
    if chars is not None:
        return int(chars)
    return len(_row_field(row, "reasoning_sealed") or _row_field(row, "reasoning") or "")


def _has_calls(row: Mapping[str, Any]) -> bool:
    flag = _row_field(row, "has_calls")
    if flag is not None:
        return bool(flag)
    return _row_field(row, "tool_calls") is not None


def _measured_prompt_tokens(
    conversation: aiosqlite.Row | Mapping[str, Any],
    message_rows: Sequence[aiosqlite.Row | Mapping[str, Any]],
    summary: tuple[str, str] | None,
    *,
    offered: Sequence[Mapping[str, Any]] | None = None,
    resend_reasoning: bool = False,
    flatten: bool = False,
    flat_turns: AbstractSet[Any] = frozenset(),
    running_turn_id: str | None = None,
) -> int | None:
    """The latest assistant reply's ``prompt_tokens`` — the engine's own count
    of everything before that reply — or None when there is no usable one:
    no reply, a pre-M4 row, usage never arrived, or a compaction written
    after the reply (the payload shrank; the count describes a payload that
    will not be sent again). Shared by the meter and the send gate,
    which must agree.

    Adjusted, never dropped, to what the next request carries: when the
    tools list it will carry (``offered``) differs from the one that reply's
    request carried (its stamp), by the definitions' estimate on both sides
    — plus the template allowance when the chat gains tools, never
    subtracted when it loses them (the real overhead may have been far
    smaller, and taking off what was never sent would make the gate
    optimistic); and when that reply ended a finished tool turn whose step
    traces the next request no longer replays (``resend_reasoning`` off, a
    flattened payload, or that turn among ``flat_turns`` —
    ``Layout.flat_turns``), less those traces — the ones before it: a turn
    the change limit ended has a step row as its latest reply, and a
    reply's own trace is not in its count; and once that reply has ended,
    less ``WRITE_EXCESS_SHARE`` quarters of what its request carried of the
    reply's ok writes as sent beyond their stand-ins (``raw_write_excess``,
    stamped only when that request did carry them: the next request
    replays them as stand-ins). That one is an estimate taken off a
    measurement, and characters/4 overstates prose's tokens, so only a
    share comes off: the meter errs high. Floored at 0."""
    latest = next((row for row in reversed(message_rows) if row["role"] == "assistant"), None)
    if latest is None or latest["prompt_tokens"] is None:
        return None
    compacted_since = (
        summary is not None
        and conversation["summary_created_at"] is not None
        and _iso(conversation["summary_created_at"]) >= _iso(latest["created_at"])
    )
    if compacted_since:
        return None
    measured = int(latest["prompt_tokens"])
    stamp, now = _row_field(latest, "tools_hash"), tools.tools_hash(offered)
    if stamp != now:
        measured += tools.est_tools_tokens(offered) - int(_row_field(latest, "tools_est") or 0)
        if stamp is None:
            measured += tools.TOOLS_TEMPLATE_ALLOWANCE_TOKENS
    turn_id = _row_field(latest, "turn_id")
    if turn_id is None or turn_id != running_turn_id:
        measured -= int(_row_field(latest, "raw_write_excess") or 0) * WRITE_EXCESS_SHARE // 4
    flat = flatten or turn_id in flat_turns
    if turn_id is not None and turn_id != running_turn_id and (flat or not resend_reasoning):
        measured -= sum(
            _trace_chars(row) // 4
            for row in message_rows
            if _row_field(row, "turn_id") == turn_id and _has_calls(row) and row is not latest
        )
    return max(0, measured)


async def _usage_on(db: aiosqlite.Connection, endpoint_id: str) -> bool:
    """The endpoint's ``send_include_usage``: whether its chats may be
    offered the write tools (``tools.writes_offered``). A removed endpoint
    offers none (its turn is being stopped)."""
    cursor = await db.execute(
        "SELECT send_include_usage FROM endpoints WHERE id = ? AND removed_at IS NULL",
        (endpoint_id,),
    )
    row = await cursor.fetchone()
    return row is not None and bool(row["send_include_usage"])


def _reserved(settings_row: aiosqlite.Row | Mapping[str, Any]) -> int:
    """What every gate holds back from the window: the one output cap
    plus the clamp margin, so ``min(cap, C − size − margin) == cap`` for
    every admitted payload and the clamp never silently degrades a reply."""
    return int(settings_row["max_output_tokens"]) + upstream.CLAMP_MARGIN_TOKENS


async def _conversation_row_gone(conn: aiosqlite.Connection, conversation_id: str) -> bool:
    """True when the conversation row is provably absent — the delete-race
    classifier for a generation task's ``IntegrityError``. Best effort: any
    failure here reads as "not proven gone", so the caller falls back to the
    generic internal handling rather than masking the original error."""
    try:
        await conn.rollback()  # clear the failed transaction before reading
        cursor = await conn.execute("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,))
        return await cursor.fetchone() is None
    except Exception:  # noqa: BLE001 — a dead DB must not replace the original error
        return False


async def _carried_wire(
    conn: aiosqlite.Connection, conversation_id: str, turn_id: str
) -> list[dict[str, Any]]:
    """The pieces a start row carried, in the wire shape."""
    carried = await mail.carried_by(conn, conversation_id)
    return [mail.wire(piece) for piece in carried.get(turn_id, [])]


# History assembly under a model row without ``vision`` (``IMAGE_OMITTED_NOTE``):
# the once-per-send notice.
IMAGES_OMITTED_NOTICE = {
    "code": "images_omitted",
    "detail": (
        "images in this conversation, attached or viewed by the model, are no longer sent:"
        " the model can't see images"
    ),
}
# The same for a chat whose model lost its tools: its tool turns go as text.
TOOLS_FLATTENED_NOTICE = {
    "code": "tools_flattened",
    "detail": "This model can't use tools now; earlier file reads are sent to it as text.",
}


def attachments_missing_notice(count: int, viewed: int = 0) -> dict[str, str]:
    """A send whose project-file pictures couldn't be made again — ``count``
    attachments (a PDF once), ``viewed`` pictures a tool showed: those go as
    the "no longer available" note and a viewed picture's own note, and the
    reader is told once."""
    named: list[str] = []
    if count:
        named.append("1 attachment" if count == 1 else f"{count} attachments")
    if viewed:
        named.append(
            "1 picture the model viewed" if viewed == 1 else f"{viewed} pictures the model viewed"
        )
    if not viewed:
        why = "its picture" if count == 1 else "their pictures"
    else:
        why = "it" if count + viewed == 1 else "they"
    detail = f"{' and '.join(named)} couldn't be sent this time: {why} couldn't be made again."
    return {"code": "attachments_missing", "detail": detail}


def mail_left_waiting_notice(count: int, *, notes_only: bool = True) -> dict[str, Any]:
    """A send that carries some of the mail waiting for its chat but not
    all: the rest didn't fit its window and keeps waiting — notes, or
    messages when answers or notices are among them."""
    noun = "note" if notes_only else "message"
    what = f"1 {noun}" if count == 1 else f"{count} {noun}s"
    was = "doesn't" if count == 1 else "don't"
    return {
        "code": "mail_left_waiting",
        "detail": (
            f"{what} from other chats {was} fit in this chat's window and"
            f" {'is' if count == 1 else 'are'} still waiting. Compact to make room."
        ),
        "count": count,
    }


def mail_left_out_notice(pieces: Sequence[mail.Piece]) -> dict[str, Any]:
    """A send answering a question whose arrived answers (or the question
    restated) were too long for its window: their labels alone rode, the
    model told they were left out."""
    what = [
        f"{piece.sender_title or 'another chat'}'s"
        f" {'answer' if piece.kind == mail.ANSWER else 'question'}"
        for piece in pieces
    ]
    listed = what[0] if len(what) == 1 else f"{', '.join(what[:-1])} and {what[-1]}"
    one = len(pieces) == 1
    return {
        "code": "mail_left_out",
        "detail": (
            f"{listed} {'was' if one else 'were'} too long for this chat's window, so the reply"
            f" was told {'it was' if one else 'they were'} left out. To answer with"
            f" {'it' if one else 'them'}, Undo and make room (Compact, or a model with a larger"
            " window)."
        ),
        "count": len(pieces),
    }


class Refusal(Exception):
    """A turn refused in its pre-flight, before anything is written:
    ``code`` names why (what the scheduler decides an automatic turn's
    dispatching piece becomes by), ``status`` and ``detail`` the send
    route's HTTP answer, unchanged. ``earlier`` is the pre-flight sweep's
    notice when it took an earlier reply back first (the route says so
    beside the refusal)."""

    def __init__(self, code: str, status: int, detail: Any) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail
        self.earlier: dict[str, Any] | None = None


# A row made from a project file is claimable only by a chat of that
# project (a Simple chat, NULL, matches none, as the version's project_id is
# never NULL), and only while its version is visible and its file live — no
# path leaves an unsent row on any other version; this is the belt. A tool's
# picture is never the person's to send, whatever state it is found in. A
# row sealed for an encrypted project goes only to a chat of it, and such a
# chat takes only rows sealed for it (the claim trigger holds the same).
_SAME_PROJECT = (
    " AND a.origin IS NULL AND (a.version_id IS NULL OR (v.project_id IS ?"
    " AND v.hidden_at IS NULL AND v.entry_id IS NOT NULL)) AND a.sealed_for IS ?"
)
_CLAIM_SELECT = (
    f"SELECT {attachments.ATTACHMENT_ROW}{attachments.LATEST_COLS} FROM attachments a"
    f"{attachments.VERSION_JOIN}{attachments.LATEST_JOIN}"
    " WHERE a.user_uid = ? AND a.message_id IS NULL"
)


async def _claimable_attachments(
    db: aiosqlite.Connection, uid: str, attachment_ids: list[str], project_id: str | None
) -> list[aiosqlite.Row]:
    """The requester's UNLINKED uploads for ``attachment_ids`` (deduplicated
    by the caller), in upload order — or 404. An id that is missing, another
    user's, already linked to a message, or made from a project file of a
    project other than ``project_id`` (the chat's; None for a Simple chat)
    gets the same answer: not-found and not-yours must be indistinguishable
    (isolation rule). M8.6: a document id brings its unlinked pages along
    (``source_id``), so a send names the PDF once and the pages ride with it
    — the caller links every row returned here. Read-only: the claim itself
    is ``_link_attachments``, inside the send transaction. Refuses with
    ``Refusal`` (its route's 404, or 422 ``page_without_document``)."""
    if not attachment_ids:
        return []
    sealed_for = filestore.sealing(project_id)
    placeholders = ",".join("?" * len(attachment_ids))
    cursor = await db.execute(
        f"{_CLAIM_SELECT} AND a.id IN ({placeholders}){_SAME_PROJECT}"
        " ORDER BY a.created_at, a.rowid",
        (uid, *attachment_ids, project_id, sealed_for),
    )
    rows = list(await cursor.fetchall())
    if len(rows) != len(attachment_ids):
        raise Refusal("attachment_not_found", 404, "attachment not found")
    documents = [row["id"] for row in rows if row["kind"] == "document"]
    # M8.13: a page is claimed through its document, never alone — a lone
    # page would leave the document unlinked for the janitor and an Undo
    # with nothing to return.
    if any(
        row["kind"] == "image"
        and _row_field(row, "source_id") is not None
        and row["source_id"] not in documents
        for row in rows
    ):
        raise Refusal(
            "page_without_document",
            422,
            {"error": "page_without_document", "detail": "name the PDF, not its pages"},
        )
    if documents:
        placeholders = ",".join("?" * len(documents))
        cursor = await db.execute(
            f"{_CLAIM_SELECT} AND a.source_id IN ({placeholders}){_SAME_PROJECT}"
            " ORDER BY a.source_id, a.page",
            (uid, *documents, project_id, sealed_for),
        )
        seen = {row["id"] for row in rows}
        rows.extend(row for row in await cursor.fetchall() if row["id"] not in seen)
    return rows


def _attachment_title(row: aiosqlite.Row | Mapping[str, Any]) -> str:
    """An attachment-only first message's title: the display filename, or
    for a project file the last segment of its path."""
    name: str = row["filename"]
    if _row_field(row, "version_id") is None:
        return name
    return PurePosixPath(name).name or name


async def _mail_plan(
    db: aiosqlite.Connection,
    conversation_id: str,
    carry: Sequence[str],
    uid: str,
    in_project: bool,
) -> mail.Plan:
    """What a send answers and carries (``mail.plan``): nothing but the
    mail waiting here without ``carry``; a Simple chat none. A carried id
    that is no request of the owner's to this chat is 404 (another user's
    alike); a note 422 ``not_a_request``; a request no longer waiting to be
    answered here 409 ``{error: "request_unavailable", reason}`` —
    ``reason`` ``not_sent``, ``in_progress``, ``answered``, ``dismissed``
    or ``withdrawn``."""
    if not in_project:
        if carry:
            raise Refusal("mail_not_found", 404, "mail not found")
        return mail.Plan()
    try:
        return await mail.plan(db, conversation_id, carry, owner_uid=uid)
    except mail.CarryRefused as refused:
        if refused.code == "not_found":
            raise Refusal("mail_not_found", 404, "mail not found") from None
        if refused.code == "not_a_request":
            raise Refusal("not_a_request", 422, {"error": "not_a_request"}) from None
        raise Refusal(
            "request_unavailable", 409, {"error": "request_unavailable", "reason": refused.code}
        ) from None


async def _min_free_bytes(app: FastAPI, db: aiosqlite.Connection) -> int:
    caps = await limits.in_force(db, app.state.settings)
    return caps["min_free_disk_mb"] * limits.MIB


def _drift(collected: Sequence[Any], remade: copies.Remade) -> int:
    """How much larger the copies on disk are than their rows say."""
    return sum(max(0, remade.on_disk.get(row["id"], 0) - int(row["size"])) for row in collected)


def _stamped_reply(message_rows: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the latest reply's request carried tools."""
    latest = next((row for row in reversed(message_rows) if row["role"] == "assistant"), None)
    return latest is not None and _row_field(latest, "tools_hash") is not None


def _parse_prefs(raw: str | None) -> dict[str, Any] | None:
    """Stored ``composer_prefs`` JSON → object, None when never saved. Only
    ``save_draft`` writes the column, but a bad row must degrade, never 500."""
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


async def swept_notice(
    app: FastAPI, db: aiosqlite.Connection, conversation_id: str
) -> dict[str, Any] | None:
    """``sweep_back``'s notice alone."""
    notice, _ = await sweep_back(app, db, conversation_id)
    return notice


async def sweep_back(
    app: FastAPI, db: aiosqlite.Connection, conversation_id: str
) -> tuple[dict[str, Any] | None, str | None]:
    """A turn's pre-flight sweep of the conversation's unfinished turn
    (``turns.sweep_unfinished``), leaving it be when a generation holds the
    chat by then (another request's, started after the in-flight check).
    One that fails is ``Refusal`` 503 ``{"error": "busy"}`` — the chat is
    never wedged on a raw 500 — and one that took file changes back is the
    ``earlier_reply_undone`` notice, ``{code, detail, files}`` (``files``:
    ``RevertReport.out()``); one that only put text back in the composer is
    that notice with ``files: []``. With the notice, the text put back
    (``Swept.draft_text``), or None."""
    try:
        swept = await turns.sweep_unfinished(
            db, app.state.settings.data_dir, conversation_id, running=hub.generating
        )
    except Exception as exc:  # noqa: BLE001 — refused, never a raw 500
        logger.warning(
            "unfinished turn of conversation %s not swept: %s", conversation_id, type(exc).__name__
        )
        raise Refusal("busy", 503, {"error": "busy"}) from None
    if not swept.files:
        if swept.text:
            notice = {
                "code": "earlier_reply_undone",
                "detail": turns.EARLIER_TEXT_BACK,
                "files": [],
            }
            return notice, swept.draft_text
        return None, None
    files = swept.files.out()
    detail = f"{toolloop.EARLIER_REPLY_UNDONE} {toolloop.file_sentences(files)}".strip()
    return {"code": "earlier_reply_undone", "detail": detail, "files": files}, swept.draft_text


@dataclass(frozen=True)
class Dispatch:
    """What the scheduler settled before an automatic turn's pre-flight: the
    mail that dispatched it and the chat's epoch when it did."""

    dispatching: str
    epoch: int


@dataclass(frozen=True, kw_only=True)
class TurnPlan:
    """What a turn's pre-flight settled, for its generation task: the chat
    and its owner, the message with its uploads, the mail it carries and
    what it answers (``mail_plan``), the notices said so far, the model and
    the history as the fit check reckoned them, the tools offered and the
    limits in force (``hop_budget`` and ``chain_changes``: a chain's budgets
    should this turn start one). ``holder`` is the buffered response's
    mailbox (the rows the task wrote, or its exception) and ``late_notices``
    its queued notice; ``earlier`` is the sweep's notice (``noted``, as a
    terminal's field), carried until the stream has said it.

    An automatic turn (``origin`` ``auto``): the piece that dispatched it,
    the request it answers (``target``), its ``chain``, what it does
    (``work``) and for whom (``for_chat``), and which of its chain's replies
    it is (``reply``, ``{n, of}``).

    ``relayed``: the turn carries another chat's words — any mail piece, a
    reminder or an arrived answer — or is automatic: its writes are kept as
    proposals (``tools.relayed_result``), as they are in a chat whose
    history or summary holds such words (``mail.relayed_context``)."""

    app: FastAPI
    conversation_id: str
    uid: str
    project_id: str | None
    content: str
    title_source: str
    attachment_rows: list[aiosqlite.Row]
    attachment_ids: list[str]
    mail_plan: mail.Plan
    carried: list[mail.Piece]
    left: list[mail.Piece]
    epoch: int
    earlier: dict[str, Any] | None
    noted: dict[str, Any]
    notices: list[dict[str, Any]]
    late_notices: list[dict[str, Any]]
    holder: dict[str, Any]
    data_dir: Path
    http_client: httpx.AsyncClient
    endpoint_row: dict[str, Any]
    model_settings: dict[str, Any]
    reasoning_level: str
    streamed: bool
    assembly: dict[str, Any]
    estimate: int
    room: int
    reckoned: int
    picture_tokens: int
    image_bytes: int
    weight: int
    offered: list[dict[str, Any]] | None
    tools_stamp: tuple[str | None, int | None]
    pictures: bool
    writes: bool
    step_limit: int
    changes_max: int
    messages_max: int
    quota: int
    min_free_bytes: int
    origin: str = USER
    hop_budget: int = mail.HOP_BUDGET
    chain_changes: int = mail.CHANGES_ALLOWED
    dispatching: str | None = None
    target: str | None = None
    chain: str | None = None
    work: str | None = None
    for_chat: dict[str, Any] | None = None
    reply: dict[str, int] | None = None
    chat_title: str | None = None
    relayed: bool = False
    # The client's last-saved draft (``draft_seen``), and the text the
    # pre-flight sweep put back on top of the draft: which stored draft
    # is this send's own autosave (``turns.unclaimed_draft``).
    draft_seen: str | None = None
    swept_text: str | None = None
    # A Regenerate's re-send, or an Answer: the stored draft is never this
    # send's own.
    keep_draft: bool = False
    # A Regenerate's message, which its take-back put on top of the draft:
    # the insert takes it off again.
    taken_text: str | None = None

    @property
    def automatic(self) -> bool:
        return self.origin == AUTO

    def auto_holder(self) -> dict[str, Any]:
        """What an automatic turn's generation says it is doing (the hub's
        ``holder``): its chat's title, for whom, what, which reply of its
        chain, what it answers and what dispatched it."""
        return {
            "title": self.chat_title,
            "for": self.for_chat,
            "kind": self.work,
            "reply": self.reply,
            "targets": [self.target] if self.target else [],
            "dispatching": self.dispatching,
            "chain": self.chain,
        }

    def message(
        self,
        role: str,
        text: str,
        trace: str | None = None,
        prompt_tokens: int | None = None,
        turn_id: str | None = None,
    ) -> dict[str, Any]:
        """A row of this turn as the task inserts it and the wire carries it."""
        # reasoning_enabled = "a trace was received": deriving it from the
        # level would write false beside a stored trace on an always-on row.
        message_id = uuid4().hex
        return {
            "id": message_id,
            "role": role,
            "content": text,
            "reasoning": trace,
            "reasoning_enabled": bool(trace),
            "reasoning_level": self.reasoning_level,
            "streamed": self.streamed,
            # History since M5.2: the wire shape keeps the key (old rows carry
            # it) while the insert no longer writes the column.
            "long_response": False,
            "prompt_tokens": prompt_tokens,
            "created_at": _now(),
            "attachments": [],
            # A turn's first row is its own turn.
            "turn_id": turn_id or message_id,
            "tool_calls": None,
            "tool_call_id": None,
            "tool_name": None,
            "tool_status": None,
            "tool_summary": None,
        }


def auto_kept_notice(limit: int, *, proposed: bool = False) -> dict[str, str]:
    """An automatic turn's kept end: no message of the user's to ask for
    the rest in; ``proposed``, its changes were proposals."""
    kept = (
        "The changes it proposed are kept for you to apply."
        if proposed
        else "The files it changed are kept."
    )
    return {
        "code": toolloop.CHANGES_LIMIT,
        "detail": (
            f"This automatic reply stopped at its limit of {tools._count(limit, 'file change')}."
            f" {kept}"
        ),
    }


# How each end of an automatic turn settles the mail that dispatched it:
# ``gave_up`` — the user's Stop (of the chat, or of the whole project): the
# question is held for a hand answer and its asker told at once; ``failed``
# the same with the failure's code; ``paused`` — put back to wait, its
# chain paused (a restart, Project Mode off, its key gone); ``requeued`` — put back to
# wait as it was (a person's send pre-empting it, a delete, a withdrawn
# request).
_CANCEL_ENDS: dict[str, tuple[str, str | None]] = {
    "stop": ("gave_up", "stopped"),
    "project_stop": ("gave_up", "stopped"),
    "drain": ("paused", "restart"),
    "mode_off": ("paused", "mode_off"),
    toolloop.PROJECT_MODE_OFF: ("paused", "mode_off"),
    "key": ("paused", "key"),
    "preempted": ("requeued", None),
    "delete": ("requeued", None),
    "request_withdrawn": ("requeued", None),
}


async def arm_chain(db: aiosqlite.Connection, chain_id: str, project_id: str | None) -> bool:
    """A chain an encrypted project's user turn started keeps K for its
    automatic replies; when the unlock behind the turn has ended since (a
    Lock during it), the chain starts paused ``key`` instead. True when it
    armed a chain that held no key before (the caller's to drop should its
    commit fail)."""
    if not codec.is_encrypted(project_id) or project_id is None:
        return False
    fresh = keyring.chain_key(chain_id) is None
    armed = keyring.arm_chain(chain_id, project_id)
    if not armed:
        await db.execute(
            "UPDATE mail_chains SET paused = 'key' WHERE id = ? AND paused IS NULL", (chain_id,)
        )
    async with db.execute("SELECT owner_uid FROM projects WHERE id = ?", (project_id,)) as cur:
        owner = await cur.fetchone()
    if owner is not None:
        feed.refresh_project(owner[0], project_id)
    return armed and fresh


def _auto_end(end: str, *, relayed: bool = False) -> tuple[str, str | None]:
    """``(outcome, code)`` of an automatic turn's end: a cancel's reason, an
    early end's or a failure's code — a step-limit end put down to refused
    writes (``relayed``: ``toolloop.TurnEnded.relayed``) named by the rule."""
    if end in _CANCEL_ENDS:
        return _CANCEL_ENDS[end]
    if relayed and end in toolloop.RELAYED_ENDS:
        return ("failed", tools.RELAYED_READ_ONLY)
    return ("failed", end if end in mail.FAILURE_CODES else "internal")


@dataclass(frozen=True, slots=True)
class _Spent:
    """What an automatic turn that failed took before it ended: the chains
    it is charged to, its model requests and its model time."""

    chains: tuple[str, ...]
    requests: int
    seconds: int


def _auto_settle(
    plan: TurnPlan, outcome: str, code: str | None, spent: _Spent
) -> turns.Settle | None:
    """What an automatic turn's end does to its mail, in the rollback's
    transaction once what it carried waits again (``_auto_end``): a give-up
    holds what it answered and took, and tells the asker; a failure is also
    charged to its run of replies (``mail.charge_ended``), a person's Stop
    never. Closed over plain values: it may wait for a later sweep."""
    conversation_id, uid, chain = plan.conversation_id, plan.uid, plan.chain
    dispatching = plan.dispatching
    targets = [plan.target] if plan.target else []
    carried = [piece.id for piece in plan.carried if piece.id]
    if dispatching:
        carried.append(dispatching)
    if outcome in ("gave_up", "failed") and code is not None:
        charged = spent.chains if outcome == "failed" else ()

        async def give_up(conn: aiosqlite.Connection) -> None:
            await mail.give_up(
                conn,
                conversation_id,
                dispatching=dispatching,
                targets=targets,
                code=code,
                carried=carried,
            )
            if charged:
                await mail.charge_ended(
                    conn,
                    charged,
                    owner_uid=uid,
                    requests=spent.requests,
                    seconds=spent.seconds,
                )

        return give_up
    if outcome == "paused" and code is not None:

        async def pause(conn: aiosqlite.Connection) -> None:
            await mail.pause_chains(conn, [chain], code)

        return pause
    return None


async def _claim_guarded(conn: aiosqlite.Connection, plan: TurnPlan, start_row_id: str) -> None:
    """An automatic turn's guarded claim, in its start row's insert
    transaction: the piece that dispatched it (``mail.claim_dispatching``),
    Project Mode still on and the epoch still the one captured at dispatch —
    ``AutoAborted`` otherwise (the caller rolls everything back)."""
    if not await mail.claim_dispatching(
        conn, plan.conversation_id, start_row_id, plan.dispatching or ""
    ) or not await modes.project_on(conn):
        raise AutoAborted
    if hub.epoch(plan.conversation_id) != plan.epoch:
        raise AutoAborted(moved=True)


async def _return_moved(plan: TurnPlan) -> None:
    """The conversation moved under an automatic turn before it started: a
    dispatching request waits for the user; anything else waits to be
    dispatched again."""
    try:
        brief = await connect(db_path(plan.data_dir))
        try:
            await mail.return_dispatching(brief, plan.dispatching or "")
            await brief.commit()
        finally:
            await brief.close()
    except Exception as exc:  # noqa: BLE001 — it waits as it was, and is sent again
        logger.warning(
            "moved request not returned for conversation %s: %s",
            plan.conversation_id,
            type(exc).__name__,
        )


def _wake(plan: TurnPlan) -> None:
    """Tell the scheduler to look: a landing queued mail, or an automatic
    turn's end put some back."""
    scheduler = getattr(plan.app.state, "scheduler", None)
    if scheduler is not None:
        scheduler.wake()


async def _default_streaming(db: aiosqlite.Connection, uid: str) -> bool:
    async with db.execute(
        "SELECT default_streaming FROM user_settings WHERE uid = ?", (uid,)
    ) as cursor:
        row = await cursor.fetchone()
    return bool(row["default_streaming"]) if row is not None else True


async def plan_turn(
    app: FastAPI,
    db: aiosqlite.Connection,
    conversation: aiosqlite.Row,
    stop: Preflight,
    *,
    uid: str,
    content: str = "",
    attachment_ids: Sequence[str] = (),
    carry: Sequence[str] = (),
    reasoning_level: str | None = None,
    streamed: bool = False,
    dispatch: Dispatch | None = None,
    draft_seen: str | None = None,
    keep_draft: bool = False,
    taken_text: str | None = None,
    taken_back: dict[str, Any] | None = None,
) -> TurnPlan:
    """A turn's pre-flight, for a person's send and an automatic turn alike,
    with its pre-flight (``stop``) registered by the caller: the sweep of
    an unfinished turn, the mail it answers and carries, its uploads, the
    availability probe, the reasoning level, the tools and limits in force,
    the fit check with the mail chosen to ride, and the copies made again —
    before anything is written. ``Refusal`` names what stopped it (its
    ``earlier``: the sweep's notice); ``stop`` set meanwhile is the caller's
    to look at.

    ``dispatch`` makes it an automatic turn's (``mail.auto_plan``: the
    piece that dispatched it must still start one), with the chat owner's
    own reasoning level and Streaming preference and no text or upload; its
    file changes are what one reply may make or what its chain has left,
    whichever is less (a chain with none left refuses, never starts one
    with 0), and what its target needs must fit whole — never left out.
    ``draft_seen`` is the client's last-saved draft (``TurnPlan``);
    ``keep_draft`` a Regenerate's (the stored draft is never claimed), whose
    ``taken_back`` notice rides as the sweep's would (``earlier``)."""
    earlier, swept_text = await sweep_back(app, db, conversation["id"])
    if earlier is None:
        earlier = taken_back
    try:
        planned = await _plan(
            app,
            db,
            conversation,
            stop,
            earlier,
            uid=uid,
            content=content,
            attachment_ids=list(attachment_ids),
            carry=carry,
            reasoning_level=reasoning_level,
            streamed=streamed,
            dispatch=dispatch,
        )
    except Refusal as refused:
        refused.earlier = earlier
        raise
    if dispatch is not None:
        return planned
    return dataclasses.replace(
        planned,
        draft_seen=draft_seen,
        swept_text=swept_text,
        keep_draft=keep_draft,
        taken_text=taken_text,
    )


async def _plan(
    app: FastAPI,
    db: aiosqlite.Connection,
    conversation: aiosqlite.Row,
    stop: Preflight,
    earlier: dict[str, Any] | None,
    *,
    uid: str,
    content: str,
    attachment_ids: list[str],
    carry: Sequence[str],
    reasoning_level: str | None,
    streamed: bool,
    dispatch: Dispatch | None,
) -> TurnPlan:
    conversation_id = conversation["id"]
    project_id = conversation["project_id"]
    in_project = project_id is not None
    # Every answer from here carries it until the stream has said it.
    noted: dict[str, Any] = {"notices": [earlier]} if earlier is not None else {}
    # M8.2: what the conversation looked like when this turn was checked
    # (an automatic one's: when it was dispatched). An Undo landing inside
    # the pre-flight window below (a network round trip) moves it; the task
    # then refuses to insert (see there).
    auto: mail.AutoPlan | None = None
    if dispatch is None:
        epoch = hub.epoch(conversation_id)
        # What the turn answers and carries, read after the sweep (which may
        # have put a stranded request back to wait) and before the probe.
        plan = await _mail_plan(db, conversation_id, carry, uid, in_project)
        # Ownership before the availability probe (a network round trip): a
        # foreign or already-spent id is refused without touching upstream.
        attachment_rows = await _claimable_attachments(db, uid, attachment_ids, project_id)
    else:
        epoch = dispatch.epoch
        try:
            auto = await mail.auto_plan(db, conversation_id, dispatch.dispatching, owner_uid=uid)
        except mail.CarryRefused:
            raise Refusal(
                "request_unavailable", 409, {"error": "request_unavailable", "reason": "gone"}
            ) from None
        plan = auto.plan
        attachment_rows = []
        content = ""
    # The pages a document brought along are linked with it (M8.6).
    attachment_ids = [row["id"] for row in attachment_rows]

    available, reason, endpoint, settings_row = await check_availability(app, db, conversation)
    if available is False or endpoint is None or settings_row is None:
        raise Refusal(
            "model_unavailable", 409, {"error": "model_unavailable", "reason": reason}
        )
    if not settings_row["vision"] and any(row["kind"] == "image" for row in attachment_rows):
        raise Refusal("images_not_seen", 422, "This model can't see images")
    # An attachment-only first message titles from its first (display)
    # filename; one that only carries notes titles nothing (mail never
    # titles a chat), so the next one the user writes does.
    title_source = content or (_attachment_title(attachment_rows[0]) if attachment_rows else "")

    endpoint_row = dict(endpoint)
    model_settings = dict(settings_row)
    data_dir = app.state.settings.data_dir
    http_client = app.state.http
    # The level the request goes out at: the row's default unless the body
    # names one of the row's levels — anything else is refused, never mapped.
    # An automatic turn's is the chat's own, as its detail resolves it.
    config = reasoning.config_from_row(settings_row)
    if dispatch is not None:
        prefs = _parse_prefs(conversation["composer_prefs"]) or {}
        reasoning_level, _ = reasoning.effective_level(config, prefs.get("reasoning_level"))
        stored = prefs.get("streaming")
        streamed = stored if isinstance(stored, bool) else await _default_streaming(db, uid)
    elif reasoning_level is None:
        reasoning_level = config.default
    elif reasoning_level not in config.levels:
        raise Refusal(
            "reasoning_level",
            422,
            f"reasoning_level must be one of: {', '.join(config.levels)}",
        )

    # The history as it will be sent, this turn included — the fit check's
    # input and the task's upstream payload (assembled once; see
    # _assemble_history). Still before any insert.
    cursor = await db.execute(
        f"SELECT {_METER_COLUMNS} FROM messages WHERE conversation_id = ?"
        " ORDER BY created_at, rowid",
        (conversation_id,),
    )
    message_rows = await cursor.fetchall()
    summary = _active_summary(conversation, message_rows)
    # The tools this turn offers, taken once like vision (an admin change
    # applies from the next turn): the definitions, their stamp on every
    # reply row, and what a request carrying them is reckoned to cost. A
    # chat without them sends any earlier tool turns as text. The write
    # tools need the endpoint's usage: without it a cut call can't be seen.
    usage = bool(endpoint["send_include_usage"])
    offered = tools.offered(conversation, settings_row, usage=usage)
    writes = tools.writes_offered(conversation, settings_row, usage=usage)
    tools_stamp: tuple[str | None, int | None] = (None, None)
    if offered:
        tools_stamp = (tools.tools_hash(offered), tools.est_tools_tokens(offered))
    reckoned = tools.reckoned_tokens(offered)
    flatten = offered is None
    # What each picture counts for on this model, and whether its tools
    # show pictures (view_file), taken once like vision.
    picture_tokens = attachments.picture_cost(settings_row)
    pictures = tools.pictures_offered(conversation, settings_row)
    caps = await limits.in_force(db, app.state.settings)
    step_limit = caps["max_tool_steps"]
    changes_max = caps["max_file_changes"]
    if auto is not None:
        # The chain's shared allowance: never started with none left.
        left = auto.chain.changes_allowed - auto.chain.changes
        if left <= 0:
            raise Refusal("changes_used_up", 409, {"error": "changes_used_up"})
        changes_max = min(changes_max, left)
    messages_max = caps["max_messages"]
    quota = caps["project_quota_mb"] * limits.MIB
    min_free_bytes = caps["min_free_disk_mb"] * limits.MIB if pictures or writes else 0
    # M8.9: the pre-flight assembly is the ESTIMATE-ONLY twin — no image is
    # read before the send gate admits the task; the real assembly happens
    # there. Same shape for the fit check (image parts count the same, a text
    # attachment is charged its stored estimate).
    assembly: dict[str, Any] = {
        "vision": bool(settings_row["vision"]),
        "new_turn": {
            "role": "user",
            "content": content,
            **({"origin": AUTO} if auto is not None else {}),
        },
        "new_attachment_rows": attachment_rows,
        "system_prompt": fork.system_prompt(conversation),
        "resend_reasoning": config.resend_reasoning,
        "summary": summary,
        "flatten_tools": flatten,
        "picture_tokens": picture_tokens,
        "pictures": pictures,
        "writes": writes,
    }
    collected: list[Any] = []
    layout = Layout()
    history_estimate, omitted_images, image_bytes = await _assemble_history(
        db,
        conversation_id,
        data_dir,
        estimate_only=True,
        collect=collected,
        layout=layout,
        **assembly,
    )
    weight = sendgate.weight_of(image_bytes)
    # M8.10: heavier than the whole budget is refused here, never admitted
    # "alone" — one conversation could otherwise take the container down
    # while still inside the model's window. Compaction (which sends the
    # images as notes when over budget) or a new chat is the way out.
    max_image_bytes = sendgate.gate.max_image_bytes()
    if image_bytes > max_image_bytes:
        raise Refusal(
            "images_over_budget",
            422,
            {
                "error": "images_over_budget",
                "image_bytes": image_bytes,
                "max_image_bytes": max_image_bytes,
            },
        )
    notices: list[dict[str, Any]] = [earlier] if earlier is not None else []
    if omitted_images:
        notices.append(IMAGES_OMITTED_NOTICE)
    if flatten and layout.tool_rows and _stamped_reply(message_rows):
        # The first send since the model lost its tools; the replies after
        # it carry no stamp, so it is said once.
        notices.append(TOOLS_FLATTENED_NOTICE)
    # M8.9: the queued notice, when it fires, goes to the stream at once (the
    # wait is when it matters) and to the buffered body through this list —
    # not through ``notices``, whose loop below would emit it a second time.
    late_notices: list[dict[str, Any]] = []
    # The meter's reckoning (measured prefix + estimate of the rest)
    # and the meter's reservation (cap + margin) — one number, one line.
    measured = _measured_prompt_tokens(
        conversation,
        message_rows,
        summary,
        offered=offered,
        resend_reasoning=config.resend_reasoning,
        flatten=flatten,
        flat_turns=layout.flat_turns,
    )
    estimate = upstream.prompt_size(
        history_estimate, measured, reckoned, layout.tail_tokens, picture_tokens=picture_tokens
    )
    reserved = _reserved(settings_row)
    room = int(settings_row["context_length"]) - reserved
    # Checked without the mail: the notes waiting here never refuse the
    # user's own send.
    if estimate > room:
        raise Refusal(
            "context_overflow",
            422,
            {
                "error": "context_overflow",
                "estimate": estimate,
                "room": room,
                "context_length": int(settings_row["context_length"]),
                "reserved": reserved,
            },
        )
    # What the requests it answers need rides first — each carried
    # request, a waiting one's arrived answers, a reminder of a question
    # since summarized — then the mail waiting here, in arrival order, as
    # far as it fits what the send leaves (``mail.select_carried``,
    # reckoned conservatively); the rest keeps waiting and the send says
    # so. What an answered request needs must fit, or nothing is sent.
    waiting_count = sum(1 for piece in plan.pieces if piece.id) + len(plan.riding)
    carried: list[mail.Piece] = []
    chosen = (
        await asyncio.to_thread(mail.select_carried, plan, room - estimate)
        if waiting_count or plan.pieces
        else []
    )
    if chosen is None:
        raise Refusal(
            "mail_does_not_fit",
            422,
            {"error": "mail_does_not_fit", "waiting": waiting_count, "answering": True},
        )
    riding_ids = {piece.id for piece in plan.riding}
    needed = [piece for piece in chosen if not piece.id or piece.id not in riding_ids]
    tries = [chosen] if len(chosen) == len(needed) else [chosen, needed]
    for trial in tries if chosen else []:
        with_mail = {**assembly, "new_mail": trial}
        mail_layout = Layout()
        mail_history, _, _ = await _assemble_history(
            db, conversation_id, data_dir, estimate_only=True, layout=mail_layout, **with_mail
        )
        with_estimate = upstream.prompt_size(
            mail_history,
            measured,
            reckoned,
            mail_layout.tail_tokens,
            picture_tokens=picture_tokens,
        )
        if with_estimate <= room:
            assembly, estimate, carried = with_mail, with_estimate, trial
            break
    left_out = [piece for piece in carried if piece.hold == mail.LEFT_OUT]
    if plan.pieces and (not carried or (auto is not None and left_out)):
        # An automatic turn's target never goes with a part left out.
        raise Refusal(
            "mail_does_not_fit",
            422,
            {"error": "mail_does_not_fit", "waiting": waiting_count, "answering": True},
        )
    if left_out:
        notices.append(mail_left_out_notice(left_out))
    taken = {piece.id for piece in carried}
    left = [piece for piece in plan.riding if piece.id not in taken]
    if left:
        notices.append(
            mail_left_waiting_notice(
                len(left), notes_only=all(piece.kind == mail.NOTE for piece in left)
            )
        )
    if not content and not attachment_rows and not carried:
        if not waiting_count:
            raise Refusal("empty", 422, "content must not be empty")
        raise Refusal(
            "mail_does_not_fit", 422, {"error": "mail_does_not_fit", "waiting": waiting_count}
        )
    if collected:
        # Project-file pictures live in a cache a restore empties: made
        # again here, before admission. The gate weighs what is on disk
        # when a remake came out larger than the rows (rows are
        # write-once).
        remade = await copies.remake(
            app,
            uid,
            collected,
            min_free_bytes=await _min_free_bytes(app, db),
            stop=stop,
        )
        image_bytes += _drift(collected, remade)
        weight = sendgate.weight_of(image_bytes)
        if image_bytes > max_image_bytes:
            raise Refusal(
                "images_over_budget",
                422,
                {
                    "error": "images_over_budget",
                    "image_bytes": image_bytes,
                    "max_image_bytes": max_image_bytes,
                },
            )
        if remade.missing_attachments or remade.missing_viewed:
            notices.append(
                attachments_missing_notice(remade.missing_attachments, remade.missing_viewed)
            )

    automatic: dict[str, Any] = {}
    if auto is not None:
        automatic = {
            "origin": AUTO,
            "dispatching": auto.dispatching.id,
            "target": auto.target.id if auto.target is not None else None,
            "chain": auto.chain.id,
            "work": auto.work,
            "for_chat": auto.for_chat,
            "reply": {"n": auto.chain.used + 1, "of": auto.chain.budget},
            "chat_title": conversation["title"],
        }
    return TurnPlan(
        app=app,
        conversation_id=conversation_id,
        uid=uid,
        project_id=project_id,
        content=content,
        title_source=title_source,
        attachment_rows=attachment_rows,
        attachment_ids=attachment_ids,
        mail_plan=plan,
        carried=carried,
        left=left,
        epoch=epoch,
        earlier=earlier,
        noted=noted,
        notices=notices,
        late_notices=late_notices,
        # Cross-task mailbox: the generation deposits the persisted message
        # payloads (and any internal exception) for the non-streaming response.
        holder={},
        data_dir=data_dir,
        http_client=http_client,
        endpoint_row=endpoint_row,
        model_settings=model_settings,
        reasoning_level=reasoning_level,
        streamed=streamed,
        assembly=assembly,
        estimate=estimate,
        room=room,
        reckoned=reckoned,
        picture_tokens=picture_tokens,
        image_bytes=image_bytes,
        weight=weight,
        offered=offered,
        tools_stamp=tools_stamp,
        pictures=pictures,
        writes=writes,
        step_limit=step_limit,
        changes_max=changes_max,
        messages_max=messages_max,
        quota=quota,
        min_free_bytes=min_free_bytes,
        hop_budget=caps["hop_budget"],
        chain_changes=caps["max_file_changes"],
        relayed=auto is not None or bool(carried),
        **automatic,
    )


async def run_turn(plan: TurnPlan, generation: Generation) -> None:
    """A turn's generation task, run detached on the hub: the turn's
    requests and tool steps, then its landing — or the rollback every early
    end, failure and Stop takes, each with its terminal event (the send
    route's docstring has the contract). An automatic turn's terminals
    carry no ``draft`` but its ``outcome`` (``_auto_end``; ``pending`` when
    its rollback failed) and a cancel's ``reason``, and its landing charges
    its chain (``mail.charge``), a failure too (``_auto_settle``); the
    scheduler is woken after every landing, whose mail may start another
    chat's turn."""
    # Own connection: the request-scoped one closes when the HTTP request
    # ends, and this task must outlive any client. Opened INSIDE the try
    # so a cancel landing during connect still yields the terminal event.
    conn: aiosqlite.Connection | None = None
    held = 0
    pending: asyncio.Task[None] | None = None
    # Chains this turn's landing armed whose commit has not happened yet.
    uncommitted_arms: list[str] = []
    # The pictures the history carries, which each step's pictures add to.
    turn = toolloop.TurnState(image_bytes=plan.image_bytes)
    # Whether the stream has carried the sweep's notice: a terminal before
    # it carries the notice itself (``unsaid``).
    announced = plan.earlier is None

    def unsaid() -> dict[str, Any]:
        return {} if announced else dict(plan.noted)

    automatic = plan.automatic
    # What an automatic turn that fails is charged: the chains of what
    # dispatched it (and, once claimed, of what it carries), its requests.
    charged: list[str] = [plan.chain] if plan.chain else []
    requested = 0
    # The start row committed (its id set on the generation a step later).
    inserted = False

    # The draft as the rollback stored it, merged with what it held (another
    # device's text); the sent text until a rollback has written one.
    rolled: dict[str, str] = {}
    unsaved = False  # a rollback failed: no draft holds the text

    def kept_draft() -> str:
        return rolled.get("draft", plan.content)

    def returned_fields(outcome: str | None = None) -> dict[str, Any]:
        # A person's terminal returns the draft; an automatic one says
        # what became of what dispatched it, and a cancel why.
        if automatic:
            out = {"outcome": outcome or plan.holder.get("auto_outcome", "requeued")}
            if generation.cancelled:
                out["reason"] = generation.cancel_reason
            return out
        return {"draft": kept_draft(), **({"draft_unsaved": True} if unsaved else {})}

    def uploads_back(returned: turns.Returned) -> dict[str, Any]:
        """The turn's uploads in full, for a page that didn't send them (it
        was reloaded, or is another device's), less those whose file went."""
        gone = {item["id"] for item in returned}
        kept = [
            row
            for row in plan.attachment_rows
            if row["id"] not in gone and row["source_id"] not in gone
        ]
        if not kept:
            return {}
        out = attachments.returned_out(kept, int(plan.model_settings["context_length"]))
        return {"attachments": out["attachments"]}

    try:
        user_message = plan.message("user", plan.content)
        user_message["attachments"] = attachments.rows_out(plan.attachment_rows)
        if automatic:
            user_message["origin"] = AUTO
            user_message["chain_id"] = plan.chain

        async def rollback_auto(outcome: str, code: str | None) -> dict[str, Any]:
            # The turn vanishes — its file changes taken back, its rows, the
            # mail it sent withdrawn and what it carried back to wait — and
            # the end settles the mail that dispatched it (``_auto_settle``)
            # in the same transaction; the outcome is said once that has
            # committed. No draft is ever touched. The same fields as
            # ``rollback_to_draft``'s. A rollback that fails says
            # ``pending``: the end waits for the sweep or the Undo that takes
            # the turn back (``turns.hold_end``), or, nothing persisted, for
            # the scheduler to try it once more.
            seconds = 0
            if inserted:
                elapsed = datetime.now(UTC) - _iso(user_message["created_at"])
                seconds = max(0, round(elapsed.total_seconds()))
            settle = _auto_settle(plan, outcome, code, _Spent(tuple(charged), requested, seconds))
            try:
                if conn is None:
                    # Nothing persisted: only what the end says of the mail.
                    if settle is not None:
                        brief = await connect(db_path(plan.data_dir))
                        try:
                            await brief.execute("BEGIN IMMEDIATE")
                            try:
                                await settle(brief)
                                await brief.commit()
                            except BaseException:
                                await brief.rollback()
                                raise
                        finally:
                            await brief.close()
                    plan.holder["auto_outcome"] = outcome
                    return {}
                for attempt in range(2):
                    await conn.rollback()
                    try:
                        returned = await turns.return_turn(
                            conn,
                            plan.conversation_id,
                            user_message["id"],
                            draft=None,
                            reason=turn.end or "stopped",
                            carried=turns.REQUEUE,
                            data_dir=plan.data_dir,
                            settle=settle,
                        )
                        break
                    except aiosqlite.OperationalError:
                        if attempt:
                            raise
                plan.holder["auto_outcome"] = outcome
                return {"files": returned.files.out()} if returned.files else {}
            except Exception as cleanup_err:  # noqa: BLE001 — must not mask the outcome
                logger.warning(
                    "rollback cleanup failed for conversation %s: %s",
                    plan.conversation_id,
                    type(cleanup_err).__name__,
                )
                plan.holder["auto_outcome"] = "pending"
                if inserted:
                    turns.hold_end(user_message["id"], plan.conversation_id, settle)
                elif settle is not None:
                    plan.holder["pending_settle"] = settle
                return {"files_pending": True} if await left_writes() else {}

        async def rollback_to_draft(
            end: str | None = None, *, relayed: bool = False
        ) -> dict[str, Any]:
            if automatic:
                outcome, code = _auto_end(end or turn.end or "stopped", relayed=relayed)
                return await rollback_auto(outcome, code)
            # The turn vanishes — its file changes taken back, its user
            # row, and with it (the turn's cascade) every step committed
            # so far; the content returns as the server-synced draft, in
            # one transaction. Best effort: a dead DB cannot be rolled
            # back either way. Returns the terminal's fields: the
            # attachments dropped because their file or version was
            # deleted meanwhile, what the revert did to the files
            # (``files``) — or ``files_pending`` when a turn that changed
            # files couldn't be taken back: it stays for Undo or the
            # next sweep, and the message is not the composer's.
            try:
                if conn is None:
                    # Cancelled while queued at the gate or during
                    # connect: nothing persisted, but the text still
                    # returns as the draft (M8.9 — the wait can be long).
                    brief = await connect(db_path(plan.data_dir))
                    try:
                        returned = await _return_to_draft(
                            brief,
                            plan.conversation_id,
                            None,
                            plan.content,
                            seen=plan.draft_seen,
                            swept=plan.swept_text,
                            claim=not plan.keep_draft,
                        )
                    finally:
                        await brief.close()
                    rolled["draft"] = returned.draft or ""
                    return uploads_back(returned)
                for attempt in range(2):
                    await conn.rollback()
                    try:
                        returned = await _return_to_draft(
                            conn,
                            plan.conversation_id,
                            user_message["id"],
                            plan.content,
                            data_dir=plan.data_dir,
                            reason=turn.end or "stopped",
                            seen=plan.draft_seen,
                            swept=plan.swept_text,
                            claim=not plan.keep_draft,
                        )
                        break
                    except aiosqlite.OperationalError:
                        # The write lock held past sqlite's wait: once more.
                        if attempt:
                            raise
                rolled["draft"] = returned.draft or ""
                out: dict[str, Any] = uploads_back(returned)
                if returned:
                    out["dropped_attachments"] = list(returned)
                if returned.files:
                    out["files"] = returned.files.out()
                return out
            except Exception as cleanup_err:  # noqa: BLE001 — must not mask the outcome
                logger.warning(
                    "rollback cleanup failed for conversation %s: %s",
                    plan.conversation_id,
                    type(cleanup_err).__name__,
                )
                nonlocal unsaved
                unsaved = "draft" not in rolled
                return {"files_pending": True} if await left_writes() else {}

        async def left_writes() -> bool:
            # Asked of the database: a Stop that lands while a step's
            # commit runs still commits it, and skips the counting.
            if turn.changes:
                return True
            if not plan.writes:
                return False
            try:
                brief = await connect(db_path(plan.data_dir))
                try:
                    cursor = await brief.execute(
                        "SELECT 1 FROM project_file_versions WHERE owner_uid = ?"
                        " AND turn_id = ? AND message_id IS NOT NULL AND undone_at IS NULL"
                        " LIMIT 1",
                        (plan.uid, user_message["id"]),
                    )
                    return await cursor.fetchone() is not None
                finally:
                    await brief.close()
            except Exception:  # noqa: BLE001 — unknown: say they may be there
                return True

        async def internal_failure(exc: Exception) -> None:
            # Handled here, not re-raised: the hub would append a second,
            # generic error event. The non-streaming response re-raises
            # from the mailbox instead.
            plan.holder["exception"] = exc
            turn.end = "internal"
            full = diskfull.disk_full(exc, plan.data_dir)
            logger.error(
                "generation for conversation %s failed: %s",
                plan.conversation_id,
                type(exc).__name__,
            )
            dropped = await rollback_to_draft()
            await generation.append(
                {
                    "type": "error",
                    "error": "disk_full" if full else "internal",
                    "status": None,
                    "detail": diskfull.MESSAGE if full else "generation failed",
                    **returned_fields(),
                    "steps": turn.steps,
                    **dropped,
                    **unsaid(),
                }
            )

        try:
            # M8.9: admission by the conversation's image bytes, before
            # anything is persisted (a cancel while queued has nothing to
            # roll back) and before any image is read. A wait past
            # NOTICE_AFTER_S tells the reader why the reply is slow.
            # M8.10: released at the first event (see below), or in the
            # finally when the request never opened.
            held = await _admit(generation, plan.weight, plan.late_notices)
            conn = await connect(db_path(plan.data_dir))
            if hub.epoch(plan.conversation_id) != plan.epoch:
                if automatic:
                    raise AutoAborted(moved=True)
                # An Undo landed between this send's check and here: the
                # history above was assembled against turns that are gone,
                # and the commit below would wipe the draft Undo returned.
                # Nothing persisted; the message goes back to the composer —
                # stored too for a Regenerate, whose text no client holds.
                draft = plan.content
                if plan.keep_draft:
                    back = await _return_to_draft(
                        conn, plan.conversation_id, None, plan.content, claim=False
                    )
                    draft = back.draft or ""
                await generation.append(
                    {
                        "type": "error",
                        "error": "conversation_changed",
                        "status": None,
                        "detail": "the conversation changed while sending",
                        "draft": draft,
                        "steps": 0,
                        **unsaid(),
                    }
                )
                return
            # The first message the user wrote or attached something to
            # titles the chat: an earlier send that only carried notes
            # doesn't count.
            cursor = await conn.execute(
                "SELECT COUNT(*) AS n FROM messages m WHERE m.conversation_id = ?"
                " AND m.role = 'user' AND (m.content <> '' OR EXISTS ("
                "SELECT 1 FROM attachments a WHERE a.message_id = m.id))",
                (plan.conversation_id,),
            )
            row = await cursor.fetchone()
            is_first_message = row is not None and row["n"] == 0
            if automatic:
                # From here a person's send no longer pre-empts it.
                generation.begin_insert()
            await _insert_message(conn, plan.conversation_id, user_message)
            await _link_attachments(
                conn,
                plan.uid,
                plan.attachment_ids,
                user_message["id"],
                plan.project_id,
            )
            if automatic:
                await _claim_guarded(conn, plan, user_message["id"])
            # What it carries, claimed in the insert's transaction (a
            # reminder stored there first): a piece that merely rides and
            # went meanwhile simply doesn't; a request it answers that no
            # longer waits stops the turn before anything is written.
            riding = [p for p in plan.carried if not automatic or p.id != plan.dispatching]
            try:
                claimed = await mail.claim_carried(
                    conn,
                    plan.conversation_id,
                    user_message["id"],
                    riding,
                    required=plan.mail_plan.required - {plan.dispatching},
                )
            except mail.CarryRefused:
                raise RequestUnavailable from None
            if not await _still_answering(
                conn, plan.conversation_id, plan.mail_plan, unheld=automatic
            ):
                raise AutoAborted() if automatic else RequestUnavailable
            if (
                not automatic
                and plan.carried
                and not claimed
                and not plan.content
                and not plan.attachment_ids
            ):
                raise MailUnavailable
            if not automatic:
                # The composer content is a message now; the synced draft
                # clears when it is this send's own autosave (NULL, the
                # client's ``draft_seen``, or a trimmed prefix of the text),
                # and keeps only the swept text when the sweep put that on
                # top of it (``turns.unclaimed_draft``). Anything else
                # stays: text a sweep put back, or another device's. An
                # automatic turn never touches it.
                cursor = await conn.execute(
                    "SELECT draft FROM conversations WHERE id = ?", (plan.conversation_id,)
                )
                drafted = await cursor.fetchone()
                if drafted is not None and drafted["draft"] is not None:
                    stored = drafted["draft"]
                    if plan.taken_text:
                        stored = turns.without_text(stored, plan.taken_text)
                    left = turns.unclaimed_draft(
                        stored,
                        plan.content,
                        seen=plan.draft_seen,
                        swept=plan.swept_text,
                        claim=not plan.keep_draft,
                    )
                    if left != drafted["draft"]:
                        await conn.execute(
                            "UPDATE conversations SET draft = ? WHERE id = ? AND draft = ?",
                            (
                                codec.seal(plan.project_id, left),
                                plan.conversation_id,
                                codec.raw(drafted, "draft"),
                            ),
                        )
            await conn.commit()
            inserted = True
            turn_id = user_message["id"]
            if automatic:
                charged = await mail.charged_chains(conn, plan.conversation_id, turn_id)
            if plan.project_id is not None and (automatic or claimed or plan.mail_plan.targets):
                # What it claimed no longer waits (nor, taken up, needs the user).
                feed.refresh(plan.uid, project_id=plan.project_id, chats=[plan.conversation_id])
            user_message["origin"] = plan.origin
            user_message["mail"] = await _carried_wire(conn, plan.conversation_id, turn_id)
            user_message["answers"] = []
            user_message["left_waiting"] = []
            plan.holder["user_message"] = user_message
            generation.turn_id = turn_id
            turn.last_created = user_message["created_at"]
            if claimed or plan.mail_plan.targets:
                logger.info(
                    "send conversation=%s turn=%s carries mail=%d waiting=%d targets=%d",
                    plan.conversation_id,
                    turn_id,
                    len(claimed),
                    len(plan.left),
                    len(plan.mail_plan.targets),
                )

            # What the route changed about the history, before any delta
            # (the client renders it above this turn's reply).
            for notice in plan.notices:
                await generation.append({"type": "notice", **notice})
                if notice is plan.earlier:
                    announced = True

            # What the claim took is what renders: a piece gone meanwhile carries
            # nothing. Else what the history or summary still holds.
            relayed_reason: str | None = None
            if plan.offered:
                if plan.relayed and (automatic or bool(claimed)):
                    relayed_reason = tools.RELAYED_CARRIED
                elif await mail.relayed_context(conn, plan.conversation_id, excluding=turn_id):
                    relayed_reason = tools.RELAYED_CONTEXT
            context = (
                tools.ToolContext(
                    conn,
                    plan.data_dir,
                    plan.project_id,
                    plan.uid,
                    bool(plan.model_settings["vision"]),
                    pictures=plan.pictures,
                    app=plan.app,
                    max_image_dim=plan.app.state.settings.max_image_dim,
                    min_free_bytes=plan.min_free_bytes,
                    writes=plan.writes,
                    conversation_id=plan.conversation_id,
                    turn_id=turn_id,
                    quota=plan.quota,
                    live=plan.app.state.store_live,
                    changes_max=plan.changes_max,
                    messages_max=plan.messages_max,
                    mail_fit=functools.partial(
                        _mail_fit, conn, plan.uid, plan.data_dir, turn_id
                    ),
                    targets=tuple(plan.mail_plan.target_ids),
                    relayed=relayed_reason is not None,
                    relayed_reason=relayed_reason,
                )
                if plan.offered
                else None
            )

            async def landing(db: aiosqlite.Connection) -> None:
                # The mail the turn sent goes, what it carried is read, the
                # requests it targets are answered with its text once nothing
                # holds them; an automatic turn is its chain's, and charges it.
                landed = await mail.land_turn(
                    db,
                    plan.conversation_id,
                    turn_id,
                    targets=plan.mail_plan.target_ids,
                    chain=plan.chain if automatic else None,
                    budget=plan.hop_budget,
                    changes_allowed=plan.chain_changes,
                )
                # Only the person's turn arms: an automatic hop never moves the deadline.
                if (
                    landed.chain is not None
                    and not automatic
                    and await arm_chain(db, landed.chain, plan.project_id)
                ):
                    uncommitted_arms.append(landed.chain)
                if automatic:
                    await mail.charge(db, plan.conversation_id, turn_id, owner_uid=plan.uid)

            # One request per step, then the answer (see bungalow.toolloop).
            kept = False
            # Which kept end (``toolloop.KEPT_END_CODES``).
            kept_end = toolloop.CHANGES_LIMIT
            # A kept end the belt took before a step was stored: marked below.
            unmarked = False
            # How this reply's writes replay: as sent until a request with
            # them doesn't fit, then as stand-ins to its end (``shapes``).
            # The measured prefix counts only in the shape it was sent in.
            shapes: list[dict[str, bool]] = [
                {},
                {"raw_writes": False},
                {"raw_writes": False, "raw_arguments": False},
            ]
            shape = measured_in = 0
            again = False  # the same step's request, once more in a smaller shape
            while True:
                size = plan.estimate
                if turn.steps and not again:
                    # Every later request: Project Mode first (off ends
                    # the turn like a Stop), then the gate and the fit —
                    # the real payload reckoned as it goes out.
                    if not await modes.project_on(conn):
                        raise toolloop.TurnEnded(toolloop.PROJECT_MODE_OFF)
                    await generation.append(
                        {"type": "step", "n": turn.steps, "limit": plan.step_limit}
                    )
                    # Weighed again with the pictures the steps showed.
                    held = await _admit(
                        generation,
                        sendgate.weight_of(turn.image_bytes),
                        plan.late_notices,
                        step=turn.steps + 1,
                    )
                    # The gate wait has no bound: the mode is read again
                    # once admitted, as a queued request is not in flight.
                    if held and not await modes.project_on(conn):
                        raise toolloop.TurnEnded(toolloop.PROJECT_MODE_OFF)
                # Always-stream: stream=false is presentation-only, so
                # deltas are appended for reattaching subscribers either
                # way. The REAL assembly (attachments on every turn, the
                # running turn's steps with their traces) is built here,
                # under the gate, held until the response is open. The
                # user turn is a stored row by now, its uploads linked:
                # the assembly reads it back rather than taking it again.
                running = {
                    **plan.assembly,
                    "new_turn": None,
                    "new_attachment_rows": (),
                    "new_mail": (),
                    "running_turn_id": turn_id,
                }
                laid = Layout()
                history, _, _ = await _assemble_history(
                    conn,
                    plan.conversation_id,
                    plan.data_dir,
                    **running,
                    **shapes[shape],
                    layout=laid,
                )
                if turn.steps:
                    size = upstream.prompt_size(
                        history,
                        turn.measured if shape == measured_in else None,
                        plan.reckoned,
                        picture_tokens=plan.picture_tokens,
                    )
                    # Over the room: the ok writes as stand-ins, then the
                    # proposals too, reckoned whole. No reply is removed for
                    # room the raw replay alone took.
                    while size > plan.room and (smaller := _smaller_shape(shape, laid)):
                        shape = smaller
                        del history
                        laid = Layout()
                        history, _, _ = await _assemble_history(
                            conn,
                            plan.conversation_id,
                            plan.data_dir,
                            **running,
                            **shapes[shape],
                            layout=laid,
                        )
                        size = upstream.prompt_size(
                            history, None, plan.reckoned, picture_tokens=plan.picture_tokens
                        )
                    if size > plan.room:
                        raise toolloop.TurnEnded(toolloop.OUT_OF_ROOM)
                excess = laid.raw_write_excess
                again = False
                measured_in = shape
                events = upstream.chat_completion_stream(
                    plan.endpoint_row,
                    plan.model_settings,
                    history,
                    client=plan.http_client,
                    reasoning_level=plan.reasoning_level,
                    size=size,
                    tools=plan.offered,
                    ticks=True,
                    # An automatic request with no one watching is bounded.
                    idle_timeout_s=upstream.AUTO_IDLE_TIMEOUT_S if automatic else None,
                )
                requested += 1
                # M8.10: the generator owns the history now; this frame's
                # reference would otherwise keep every image alive for the
                # whole reply.
                del history
                done_event: dict[str, Any] | None = None
                coalescer = toolloop.Coalescer(generation.append)
                pending = _pending_noter(generation, step=turn.steps + 1)
                try:
                    async for event in events:
                        pending.cancel()
                        if held:
                            # The first event (``started``, at the first
                            # chunk) means the response is open: the body is
                            # sent and the encoder has dropped the images
                            # (measured: resident memory is back at idle
                            # within two seconds of the request going out and
                            # stays there for the whole reply), so the weight
                            # is returned here, not when the reply ends.
                            sendgate.gate.release(held)
                            held = 0
                        kind = event.get("type")
                        if kind == "started":
                            generation.mark_first_event()
                            continue
                        if kind == "done":
                            done_event = event
                            break
                        if kind == "tick":
                            await coalescer.tick()
                        elif kind in ("reasoning", "content"):
                            await coalescer.add(kind, event["text"])
                        else:
                            await coalescer.flush()
                            await generation.append(event)
                except upstream.UpstreamRejected as err:
                    # A later request refused with the raw replay in it: once
                    # more without. Not every engine names a request over its
                    # window (vLLM: a bare 400), so any 400 counts. Refused
                    # as over the window without it, what the steps read did
                    # not fit after all.
                    over = upstream.context_refusal(err)
                    if turn.steps and (over or err.status == 400) and _smaller_shape(shape, laid):
                        pending.cancel()
                        shape, again = len(shapes) - 1, True
                        continue
                    if turn.steps and over:
                        raise toolloop.TurnEnded(toolloop.OUT_OF_ROOM) from err
                    raise
                await coalescer.flush()
                if done_event is None:
                    raise upstream.UpstreamUnreachable("stream ended without done")
                # Calls only where tools were offered: a chat without them
                # never runs one, whatever an engine sends.
                step = (
                    upstream.step_calls(done_event, turn.used_ids)
                    if plan.offered
                    else upstream.StepCalls("final", ())
                )
                if done_event["finish_reason"] == upstream.CUT:
                    # The stream just ended. What was written stays, marked;
                    # a call it was in the middle of never runs. Nothing to
                    # keep, or an answer no person is there to judge: failed.
                    if automatic or not (done_event.get("content") or turn.steps):
                        raise upstream.UpstreamStreamFailed(200, "the model's reply ended early")
                    break
                if step.final:
                    break
                if step.cut:
                    raise toolloop.TurnEnded(toolloop.CUT_OFF)
                # Told the reply's file changes are used up (by the write
                # that took the last one), the model writes again: the
                # turn ends kept (toolloop.CHANGES_LIMIT) after this step,
                # marked in its commit. Not yet told, this step's results
                # say so. The step limit or the loop guard tripping on a
                # write once they are used up keeps it too, before the step.
                belt = turn.changes_exhausted and any(
                    call.name in tools.WRITE_TOOL_NAMES for call in step.calls
                )
                kept = belt and turn.changes_told
                # Likewise for messages: told they are used up, it sends
                # again (``toolloop.MESSAGES_LIMIT``).
                mail_belt = toolloop.MESSAGES_KEPT_END and any(
                    call.name == tools.SEND_MESSAGE for call in step.calls
                )
                if not kept and mail_belt and turn.messages_told:
                    kept, kept_end = True, toolloop.MESSAGES_LIMIT
                if turn.steps >= plan.step_limit:
                    if belt:
                        kept = unmarked = True
                        kept_end = toolloop.CHANGES_LIMIT
                        break
                    if kept:
                        unmarked = True
                        break
                    if toolloop.KEPT_ENDS and turn.proposals:
                        # A reply holding a proposal keeps it.
                        kept = unmarked = True
                        kept_end = toolloop.STEP_LIMIT
                        break
                    asked = any(call.name == tools.VIEW_FILE for call in step.calls)
                    raise toolloop.TurnEnded(
                        toolloop.STEP_LIMIT,
                        pictures=turn.pictures_exhausted if asked else None,
                        # Put down to the rule whenever the reply holds a proposal.
                        relayed=turn.relayed_refusals if turn.proposals else 0,
                    )
                if not await modes.project_on(conn):
                    raise toolloop.TurnEnded(toolloop.PROJECT_MODE_OFF)
                assert context is not None
                proposing = _proposing(context, step.calls)
                if (
                    not kept
                    and toolloop.KEPT_ENDS
                    and _holds_proposal(context, turn, done_event, proposing)
                    and turn.proposal_repeat(
                        [
                            (call.name, tools.guard_key(call))
                            for call, flagged in zip(step.calls, proposing, strict=True)
                            if flagged
                        ]
                    )
                ):
                    # The same proposal again: this step is the turn's last.
                    kept, kept_end = True, toolloop.PROPOSAL_REPEATED
                try:
                    await _run_step(
                        generation,
                        conn,
                        context,
                        turn,
                        done_event,
                        step.calls,
                        size=size,
                        raw_excess=excess,
                        room=plan.room,
                        limit=plan.step_limit,
                        message=lambda role, text, trace=None, tokens=None: plan.message(
                            role, text, trace, tokens, turn_id
                        ),
                        stamp=plan.tools_stamp,
                        holder=plan.holder,
                        per_picture=plan.picture_tokens,
                        ends_kept=kept,
                        land=landing,
                        kept_end=kept_end,
                    )
                    uncommitted_arms.clear()
                except toolloop.TurnEnded as ended:
                    if belt and ended.changes:
                        kept_end = toolloop.CHANGES_LIMIT
                    elif mail_belt and ended.messages and turn.last_row is not None:
                        kept_end = toolloop.MESSAGES_LIMIT
                    elif not (
                        kept
                        and kept_end in (toolloop.PROPOSAL_REPEATED, toolloop.MESSAGES_LIMIT)
                        and turn.last_row
                    ):
                        # A proposal repeated, or a send past the message
                        # limit, beside another repeated call keeps the
                        # steps before; anything else is removed.
                        raise
                    kept = unmarked = True
                if kept:
                    break

            # Persistence barrier: from here hub.cancel refuses — the
            # final answer (or a kept end) that has begun landing in the
            # DB is never torn back out. The steps before it were
            # committed as they ran; a kept step took it at its commit.
            generation.begin_persist()
            assistant_message: dict[str, Any] | None = None
            if kept:
                # No answer row: the turn ends on the tool rows stored so
                # far, the last one marked so no sweep takes the turn back
                # — by the kept step's commit, or here after the belt.
                if unmarked:
                    await conn.execute(
                        "UPDATE messages SET turn_end = ? WHERE id = ?",
                        (kept_end, turn.last_row),
                    )
            else:
                assistant_message = plan.message(
                    "assistant",
                    done_event.get("content") or "",
                    done_event.get("reasoning"),
                    done_event.get("prompt_tokens"),
                    turn_id,
                )
                assistant_message["created_at"] = turn.stamp()
                assistant_message["tools_hash"], assistant_message["tools_est"] = plan.tools_stamp
                assistant_message["raw_write_excess"] = excess
                assistant_message["finish_reason"] = done_event.get("finish_reason")
                await _insert_message(conn, plan.conversation_id, assistant_message)
            if not kept or unmarked:
                # The landing (a kept step's own commit already made it):
                # the mail the turn sent goes, what it carried is read,
                # and the requests it targets are answered with this
                # text once nothing holds them — the answer queued to
                # its asker in this same commit.
                await landing(conn)
            if is_first_message and plan.title_source:
                # A typed title — at creation, or a rename that landed
                # mid-generation — wins over the automatic one.
                await conn.execute(
                    "UPDATE conversations SET title = ? WHERE id = ? AND title_origin = 'auto'",
                    (
                        codec.seal(plan.project_id, plan.title_source[:TITLE_MAX_CHARS]),
                        plan.conversation_id,
                    ),
                )
            # Title-free bump: the task must never write back the title it
            # saw at send time — a mid-flight rename would be reverted.
            await conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (_now(), plan.conversation_id),
            )
            await conn.commit()
            uncommitted_arms.clear()
            plan.holder["auto_outcome"] = "landed"
            _wake(plan)
            if assistant_message is None:
                proposed = context is not None and context.relayed
                if kept_end != toolloop.CHANGES_LIMIT:
                    notice = toolloop.kept_end_notice(
                        kept_end, plan.step_limit, automatic=automatic
                    )
                elif automatic:
                    notice = auto_kept_notice(plan.changes_max, proposed=proposed)
                else:
                    notice = toolloop.kept_notice(plan.changes_max, proposed=proposed)
                plan.holder["assistant_message"] = None
                plan.holder["kept_notice"] = notice
                turn.end = kept_end
                await generation.append(
                    {
                        "type": "done",
                        "content": "",
                        "reasoning": None,
                        "finish_reason": done_event.get("finish_reason") or "tool_calls",
                        "prompt_tokens": turn.measured,
                        "turn_id": turn_id,
                        "steps": turn.steps,
                        "notices": [notice],
                    }
                )
            else:
                del assistant_message["tools_hash"], assistant_message["tools_est"]
                del assistant_message["raw_write_excess"]
                assistant_message["finish_reason"] = done_event.get("finish_reason") or "stop"
                plan.holder["assistant_message"] = assistant_message
                turn.end = "done"
                # Terminal event only AFTER the commit: "done" tells every
                # subscriber the DB now holds the outcome.
                await generation.append(
                    {
                        **{key: done_event.get(key) for key in DONE_KEYS},
                        "turn_id": turn_id,
                        "steps": turn.steps,
                    }
                )
        except asyncio.CancelledError:
            # Settled synchronously at handler entry: from here hub.cancel
            # refuses, so nothing can interrupt the rollback below.
            generation.settle()
            # Flag set = hub cancel (user Cancel, conversation delete, or
            # the shutdown drain — M1.9): roll back, then the distinct
            # terminal event — a cancel is not an error. Unset = cancelled
            # around the hub (loop teardown): re-raise, no DB writes.
            if generation.cancelled:
                turn.end = "stopped"
                dropped = await rollback_to_draft(generation.cancel_reason or "stop")
                await generation.append(
                    {
                        "type": "cancelled",
                        **returned_fields(),
                        "steps": turn.steps,
                        **dropped,
                        **unsaid(),
                    }
                )
            raise
        except toolloop.TurnEnded as ended:
            generation.settle()  # same cancel window as the upstream handler
            # An early end of a tool turn: removed whole, like a Stop,
            # with the reason named.
            turn.end = ended.reason
            dropped = await rollback_to_draft(relayed=ended.relayed > 0)
            off = ended.reason == toolloop.PROJECT_MODE_OFF
            viewed = ended.reason == toolloop.OUT_OF_ROOM and turn.pictures > 0
            unread = ended.reason == toolloop.OUT_OF_ROOM and not turn.read
            await generation.append(
                {
                    "type": "error",
                    "error": ended.reason,
                    "status": 403 if off else None,
                    "code": None,
                    "detail": toolloop.end_detail(
                        ended.reason,
                        turn.steps,
                        plan.step_limit,
                        pictures=ended.pictures,
                        viewed=viewed,
                        files=dropped.get("files"),
                        pending=bool(dropped.get("files_pending")),
                        repeated=ended.repeated,
                        relayed=ended.relayed,
                        unread=unread,
                    ),
                    "steps": turn.steps,
                    **(
                        {"repeated": ended.repeated}
                        if ended.reason == toolloop.LOOP_GUARD
                        else {}
                    ),
                    **({"relayed_refusals": ended.relayed} if ended.relayed else {}),
                    **({"limit": plan.step_limit} if ended.reason == toolloop.STEP_LIMIT else {}),
                    **({"pictures_exhausted": ended.pictures} if ended.pictures else {}),
                    **({"pictures_viewed": True} if viewed else {}),
                    **({"only_wrote": True} if unread else {}),
                    **returned_fields(),
                    **dropped,
                }
            )
        except (upstream.UpstreamUnreachable, upstream.UpstreamRejected) as err:
            # Settle BEFORE the rollback's awaits: a cancel injected there
            # would escape this handler (CancelledError is not an
            # Exception) and end the stream with no terminal event, the
            # user message stranded and the draft write-back lost.
            generation.settle()
            failure = _upstream_failure(err)
            turn.end = failure["error"]
            dropped = await rollback_to_draft()
            await generation.append(
                {
                    "type": "error",
                    **failure,
                    **returned_fields(),
                    "steps": turn.steps,
                    **dropped,
                }
            )
        except aiosqlite.IntegrityError as exc:
            generation.settle()  # same cancel window as the upstream handler
            # The conversation row can vanish at any await between the
            # route's pre-flight checks and this task's commits: a DELETE
            # completing inside the send's availability-probe window finds
            # no generation registered for wind_down to cancel, so this
            # task's first INSERT hits the FK (a wind_down that timed out
            # can strand the assistant INSERT the same way). Row provably
            # gone ⇒ the delete race, not a crash: a distinct terminal
            # (the buffered response maps it to 404) and no rollback —
            # against deleted rows its writes are 0-row no-ops. Row still
            # present ⇒ a genuine integrity failure: the internal path.
            if conn is not None and await _conversation_row_gone(conn, plan.conversation_id):
                turn.end = "conversation_gone"
                logger.info(
                    "generation for conversation %s stopped: conversation deleted mid-send",
                    plan.conversation_id,
                )
                await generation.append(
                    {
                        "type": "error",
                        "error": "conversation_gone",
                        "status": None,
                        "detail": "conversation was deleted",
                        **returned_fields("requeued"),
                        "steps": turn.steps,
                        **unsaid(),
                    }
                )
            else:
                await internal_failure(exc)
        except sendgate.OverBudget as err:
            generation.settle()  # same cancel window as the upstream handler
            # M8.10: the route's pre-check passed, then the budget shrank
            # under this send while it waited (an admin raised the upload
            # cap, or the container was resized) — before its first
            # request or a later step's. The same refusal the route
            # gives, as a terminal event; the whole turn is removed.
            turn.end = "images_over_budget"
            logger.info(
                "generation for conversation %s stopped: images over the send budget",
                plan.conversation_id,
            )
            dropped = await rollback_to_draft()
            await generation.append(
                {
                    "type": "error",
                    "error": "images_over_budget",
                    "status": None,
                    "detail": "the conversation's images exceed what one send can carry",
                    "image_bytes": err.weight // sendgate.WEIGHT_FACTOR,
                    "max_image_bytes": err.budget // sendgate.WEIGHT_FACTOR,
                    **returned_fields(),
                    "steps": turn.steps,
                    **dropped,
                    **unsaid(),
                }
            )
        except AutoAborted as aborted:
            generation.settle()  # same cancel window as the upstream handler
            # Nothing was written: the insert's transaction rolled back.
            turn.end = "aborted"
            plan.holder["auto_outcome"] = "aborted"
            if conn is not None and conn.in_transaction:
                with contextlib.suppress(Exception):
                    await conn.rollback()
            if aborted.moved and plan.dispatching is not None:
                # The user was working there: a request waits for them.
                await _return_moved(plan)
            logger.info(
                "automatic turn for conversation %s not started: %s",
                plan.conversation_id,
                aborted,
            )
            await generation.append(
                {"type": "cancelled", "outcome": "aborted", "reason": None, "steps": 0, **unsaid()}
            )
        except MailUnavailable:
            generation.settle()  # same cancel window as the upstream handler
            # Nothing to carry and nothing typed: stopped before it began.
            turn.end = "mail_unavailable"
            logger.info(
                "generation for conversation %s stopped: its notes no longer wait",
                plan.conversation_id,
            )
            dropped = await rollback_to_draft()
            await generation.append(
                {
                    "type": "error",
                    "error": "mail_unavailable",
                    "status": None,
                    "detail": "the notes it was to carry are no longer waiting",
                    "draft": kept_draft(),
                    "steps": 0,
                    **dropped,
                    **unsaid(),
                }
            )
        except RequestUnavailable:
            generation.settle()  # same cancel window as the upstream handler
            # A request it answers went meanwhile: stopped before it began.
            turn.end = "request_unavailable"
            logger.info(
                "generation for conversation %s stopped: a request it answers no longer waits",
                plan.conversation_id,
            )
            dropped = await rollback_to_draft()
            await generation.append(
                {
                    "type": "error",
                    "error": "request_unavailable",
                    "status": None,
                    "detail": "the question it answers no longer waits",
                    "draft": kept_draft(),
                    "steps": 0,
                    **dropped,
                    **unsaid(),
                }
            )
        except AttachmentUnavailable:
            generation.settle()  # same cancel window as the upstream handler
            # The route's claim check passed on another connection; a
            # concurrent send (or the janitor) took the id since. A lost
            # race, not a crash: INFO, the usual rollback, its own
            # terminal — the buffered response maps it to the route's 404.
            turn.end = "attachment_unavailable"
            logger.info(
                "generation for conversation %s stopped: attachment no longer claimable",
                plan.conversation_id,
            )
            dropped = await rollback_to_draft()
            await generation.append(
                {
                    "type": "error",
                    "error": "attachment_unavailable",
                    "status": None,
                    "detail": "attachment not found",
                    "draft": kept_draft(),
                    "steps": turn.steps,
                    **dropped,
                    **unsaid(),
                }
            )
        except Exception as exc:  # noqa: BLE001 — rollback-to-draft covers EVERY failure
            generation.settle()  # same cancel window as the upstream handler
            await internal_failure(exc)
    finally:
        for chain_id in uncommitted_arms:
            keyring.drop_chain(chain_id)
        if uncommitted_arms and plan.project_id is not None:
            feed.refresh_project(plan.uid, plan.project_id)
        if pending is not None:
            pending.cancel()
        if held:
            sendgate.gate.release(held)
        if conn is not None:
            await conn.close()
        if automatic and plan.holder.get("auto_outcome") not in (None, "landed", "aborted"):
            # Its end queued a notice or put mail back: look again.
            _wake(plan)
        if turn.changes and plan.project_id is not None:
            # Its writes changed the project's files (kept, or taken back).
            feed.files_changed(plan.uid, plan.project_id)
        if plan.offered and turn.end is not None:
            # Metadata only: the outcome and the counts, never a path,
            # an argument or a result.
            logger.info(
                "tool turn conversation=%s turn=%s steps=%d changes=%d end=%s duration_ms=%d",
                plan.conversation_id,
                generation.turn_id,
                turn.steps,
                turn.changes,
                "cut_off" if turn.end == toolloop.CUT_OFF else turn.end,
                int((time.monotonic() - turn.started) * 1000),
            )
