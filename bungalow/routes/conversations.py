"""Conversation CRUD, availability, drafts, and the send/stream surface.

Isolation rule: every query here is filtered by ``identity.uid`` in the shared
ownership helper — a conversation belonging to another user is
indistinguishable from a missing one (404, never 403).

Project Mode: while it is off, every per-conversation route refuses a
project chat with 403 ``project_mode_off`` — AFTER the ownership 404
(``usable_conversation``) — and a create naming a ``project_id`` is refused
before the project is looked up. Simple chats never notice the switch, and a
generation already running finishes and is saved.

Send architecture: EVERY send runs as a detached ``streamhub.Generation`` task
that owns the whole outcome (persistence, rollback-to-draft) on its OWN DB
connection; the request-scoped connection dies with the HTTP request and is
never used inside the task. The task is ``bungalow.turnrun``'s ``run_turn``,
handed the ``TurnPlan`` the send's pre-flight here settled; it reaches the
app through the plan, never through the request. That module also holds the
history assembly and the window's reckoning the routes here share. HTTP
clients are pure subscribers: the streaming response, the non-streaming
response, and any reattaching device all just replay-and-follow the same
event buffer. A closed tab must not lose a response.

The task ALWAYS streams from the engine (``chat_completion_stream``,
``stream: true`` unconditionally — an endpoint that cannot stream fails
loudly; a documented non-goal). The request's ``stream`` flag is
presentation-only: it selects SSE vs the buffered JSON response and is
snapshotted as ``streamed``, nothing more. ``POST …/cancel`` aborts the
in-flight task pre-persistence, rolling back to draft with a distinct
``cancelled`` terminal event.

DELETE winds down any in-flight generation — cancel, then a bounded wait —
before removing the row, because the cancelled task's rollback writes to the
rows being deleted.

Uploads (``POST /api/attachments``, unlinked rows) are claimed by the send —
validated on the request connection before anything is inserted, linked in
the generation task's transaction alongside the user-message INSERT — and
re-sent in the upstream history on every later turn (the API is stateless).
Rollback-to-draft deletes the user message, which SET NULLs the links, so the
uploads stay fetchable and re-sendable. A row made from a project file (the
attach route: it references a version and owns no bytes) is claimable only
by a chat of that file's project; its pictures are copies
(``bungalow.copies``), made again before admission when missing, and the
gate weighs them as they are on disk.

The send assembles the upstream history ONCE, on the request connection,
before anything persists — it is the input to a fit re-check against the
CURRENT model (422 with the numbers, after the availability probe) and to
the history-wide vision gate: a model row that lost ``vision`` has its
historical images omitted (a note in the turn's text) rather than relayed
to an engine that rejects them, and the send says so once via ``notices`` /
the ``notice`` event.

A conversation may carry a system-prompt SNAPSHOT (``system_prompt`` +
``system_prompt_name``, copied from the create body — never a library
reference — and changed by no route here): the history sent upstream then
starts with a ``system`` message carrying it, which the fit re-check counts.

Reasoning is a per-model LEVEL. A send names ``reasoning_level`` (null = the
pinned row's ``reasoning_default``; an explicit value must be one of the
row's levels, 422 otherwise — never a silent substitution); the resolved id
rides both message rows and picks the request fragment
(``bungalow.reasoning``). The detail serves the row's ``reasoning {shape,
levels, default}`` and the EFFECTIVE level — a stored
``composer_prefs.reasoning_level`` the row no longer has resolves to the
default, flagged ``reasoning_level_stale``. Rows with ``resend_reasoning``
replay every stored assistant trace as ``reasoning_content`` in the history,
and the fit re-check counts those characters.

Usage and compaction: the assistant row stores the engine's
``usage.prompt_tokens`` for the request that produced it (streamed sends ask
via ``stream_options`` when the endpoint's ``send_include_usage`` is set),
the detail serves the meter's ``context`` from it, and the fit check's 422
is a typed ``context_overflow`` object. ``POST …/compact`` is a second KIND
of generation on the same per-conversation slot (``bungalow.compaction`` is
the pure half): it summarizes everything up to the plan's cutoff message
with the pinned model, non-streaming, at the row's lowest reasoning level
and with a budget of its own, and on success writes ``summary`` +
``summary_upto_message_id`` + ``summary_created_at`` in one transaction;
``_assemble_history`` then omits the covered turns and merges the summary
block into the ONE system message. Availability is tri-state: the send and
compact gates refuse on a definitive False alone.

Tools: a project chat whose model row has ``tools`` sends the file tools'
definitions (``bungalow.tools``) with every request, and its generation runs
the tool loop — a step is a request that called tools; its calls run, then
the step row and its tool rows commit together and the next request
replays them, until a request answers (the only one behind the
persistence barrier) or the turn ends early and is removed whole
(``bungalow.toolloop``) — all but the change limit's end, which keeps the
turn as it stands (``toolloop.CHANGES_LIMIT``). Every request after the first re-checks Project
Mode, passes the send gate and is reckoned against the window as it goes
out. A turn's rows share its first row's ``turn_id``; Undo, the compaction
cutoff and the meter work on turns (``bungalow.turns``). A chat whose model
lost its tools sends its tool turns as text; the meter adjusts the measured
count when the tools list changes. A chat whose model also passed the
picture check is offered ``view_file``: the pictures a call shows are
attachment rows on its tool row (``origin`` ``tool``), sent with every
later request like attachments, weighed at the gate before each step, and
deleted before any message delete could leave them unsent.

Writes: a chat whose endpoint reports usage (``send_include_usage``, so a
cut-off call can be seen) is offered ``write_file``, ``edit_file`` and
``append_file`` too. A step's writes commit with the step — each re-checked
against the latest version under ``BEGIN IMMEDIATE``, every version
recording the chat, the turn, the tool row, the version it was made from
and the one the turn started from — at most ``max_file_changes`` changes per
reply, the write that takes the last saying so; other calls after a write in
the same step are deferred to the next.
Taking a turn back (Stop, every early end but the change limit's, Undo,
the sweeps, a chat's delete of an unfinished turn) takes its file changes
back with it
(``filestore.revert_turn``); the terminals and Undo say what that did
(``files``). Later requests of the same reply replay a committed write's
content as sent, up to ``toolloop.WRITE_REPLAY_CAP`` characters; later
replies, and a longer one, as a short stand-in (``toolloop.replayed_call``);
the stored row keeps it whole.

Mail (``bungalow.mail``): where the writes are offered, so are
``list_chats`` and ``send_message``. A send is stored ``pending`` in its
step's commit — at most ``max_messages`` per reply, each checked against
its recipient's window (``_mail_fit``); a request recorded against the
turn's targets, and a message to one of their askers refused — and goes
when the turn lands (``mail.land_turn``, in the answer's commit or a kept
step's); every way a turn is taken back withdraws it
(``turns.return_turn``). A user's send carries the notes,
answers and notices waiting for its chat, as many as fit in arrival order —
never refused because of them, and allowed with no text when it carries
some — claimed in its start row's insert transaction and rendered before
its text on every request from their snapshots; taking that turn back puts
them back to wait. A request rides only a send that answers it (``carry``:
the user's Answer, Answer with a note… or Send now), which targets it —
with no text of the user's, the line under what it carries asks for the
answer — and that turn's landing sends its text back as the answer once
nothing holds the request. The meter, Compact's allowance and Undo's question count
them; a chat's delete withdraws what is open to it.

Automatic replies (``bungalow.scheduler``): a request, and the answer back to
the chat that asked, start that chat's turn by themselves — through the same
pre-flight as a send (``turnrun.plan_turn``), identity the project's owner,
an empty start row marked ``origin`` ``auto``. A person's send or Compact
goes first: one that finds an automatic reply that has written nothing
stops it and goes ahead, and one that finds an automatic reply under way is
refused, 409 ``automatic_busy`` (the client greys Send; Stop is the way in).
Stop on an automatic reply gives up on its question (held here for a hand
answer, its asker told at once); Undo takes back an automatic answer that is
the latest reply, the asker keeping what it already got; the detail says who
holds the chat (``generating_kind`` ``automatic``, ``generating_for``) and
whether automatic work waits for it (``automatic``).
"""


import asyncio
import contextlib
import dataclasses
import functools
import hashlib
import json
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

import aiosqlite
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, field_validator

from bungalow import (
    attachments,
    codec,
    compaction,
    copies,
    deletion,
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
    turnrun,
    turns,
    upstream,
)
from bungalow import scheduler as scheduler_module
from bungalow.availability import check_availability
from bungalow.db import DbConnection, connect, db_path
from bungalow.feed import PING_S, feed, holder_for
from bungalow.identity import CurrentUser, Identity
from bungalow.log import logger
from bungalow.routes.prompts import PromptIn
from bungalow.streamhub import AUTO, AlreadyGenerating, Generation, Preflight, Stale, hub
from bungalow.turnrun import (
    _METER_COLUMNS,
    TITLE_MAX_CHARS,
    Layout,
    _active_summary,
    _admit,
    _assemble_history,
    _carried_wire,
    _context_out,
    _conversation_attachments,
    _drift,
    _in_flight_rows,
    _mail_pieces,
    _measured_prompt_tokens,
    _min_free_bytes,
    _now,
    _parse_prefs,
    _pending_noter,
    _reserved,
    _return_to_draft,
    _row_field,
    _stored_calls,
    _upstream_failure,
    _usage_on,
    _wire_calls,
    attachments_missing_notice,
    run_turn,
)

router = APIRouter(prefix="/api")

# Placeholder title until the first successful send sets the real one —
# unless one was typed (``title_origin`` 'user'), which nothing overwrites.
NEW_CONVERSATION_TITLE = "New conversation"
# The composer draft is the largest string a user persists; it rides
# every detail GET, so it is bounded here and not only by the body cap.
DRAFT_MAX_CHARS = 64000
# Uploads one message may link; a longer list is a 422.
MAX_ATTACHMENTS_PER_MESSAGE = 8
# Requests one send may answer together; a longer list is a 422.
MAX_CARRIED = 16

# SSE responses must never be cached or transformed by an intermediary.
SSE_HEADERS = {"Cache-Control": "no-store"}

class ConversationCreate(BaseModel):
    endpoint_id: str
    model: str
    # The snapshot the client resolved (a preset, an own custom, or a
    # one-off) — same bounds as the library; saving it there is a separate
    # POST /api/prompts by the client. None = no system prompt.
    system_prompt: PromptIn | None = None
    # A typed title; None or blank = the automatic one from the first send.
    title: str | None = None
    # The owner's project the chat is created in; None = a Simple chat.
    project_id: str | None = None
    # The first message, kept as the draft until its send takes it, so a page
    # lost in between loses nothing. One too long for a draft is left out.
    draft: str | None = None

    @field_validator("draft")
    @classmethod
    def _draft_bounds(cls, value: str | None) -> str | None:
        return value if value and len(value) <= DRAFT_MAX_CHARS else None

    @field_validator("title")
    @classmethod
    def _title_bounds(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if len(value) > TITLE_MAX_CHARS:
            raise ValueError(f"title must be at most {TITLE_MAX_CHARS} characters")
        return value or None


class ConversationRename(BaseModel):
    title: str

    @field_validator("title")
    @classmethod
    def _title_bounds(cls, value: str) -> str:
        # Stripped first, so surrounding whitespace does not count; the
        # empty case stays the route's own 422 (message unchanged).
        value = value.strip()
        if len(value) > TITLE_MAX_CHARS:
            raise ValueError(f"title must be at most {TITLE_MAX_CHARS} characters")
        return value


class MessageSend(BaseModel):
    content: str
    # Ids from POST /api/attachments. content may be "" when this is not.
    attachment_ids: list[str] = Field(default_factory=list, max_length=MAX_ATTACHMENTS_PER_MESSAGE)
    # A level id of the pinned row; null/omitted = the row's default.
    reasoning_level: StrictStr | None = None
    stream: bool = False
    # Mail ids of the requests this send answers: one waiting here (Answer,
    # Answer with a note…), or one this chat is answering whose answers
    # have arrived (Send now). content may be "" when this is not.
    carry: list[Annotated[StrictStr, Field(max_length=64)]] = Field(
        default_factory=list, max_length=MAX_CARRIED
    )
    # The client's id for this send: a Stop names it while no generation id
    # is known, and the feed's turn_started carries it.
    send_id: StrictStr | None = Field(default=None, max_length=64)
    # The client's last-saved draft: a stored draft equal to it is this
    # send's own autosave and clears (``turns.unclaimed_draft``).
    draft_seen: StrictStr | None = Field(default=None, max_length=DRAFT_MAX_CHARS)
    # Answer and Send now: what is typed in the composer stays there, so the
    # stored draft is never this send's own.
    keep_draft: StrictBool = False


class CompactIn(BaseModel):
    """Compact's optional body: ``send_id`` as a send's."""

    model_config = ConfigDict(extra="forbid")

    send_id: StrictStr | None = Field(default=None, max_length=64)


class ComposerPrefs(BaseModel):
    # The streaming toggle as a strict boolean plus an optional, nullable
    # level id — nothing else: the column is persisted user state, and an
    # unknown key would be silently wrong forever. The level is NOT checked
    # against the row here: the row can change later anyway, and the detail
    # resolves a stale id to the default (``reasoning.effective_level``).
    model_config = ConfigDict(extra="forbid")

    reasoning_level: StrictStr | None = Field(default=None, max_length=reasoning.LEVEL_ID_MAX_CHARS)
    streaming: StrictBool
    # The "Longer responses" toggle is gone; the key is tolerated (a
    # stored M1.5–M4 prefs object, or an older client, may carry it) and
    # dropped from what a draft PUT stores. A pre-M5.2 stored object still
    # echoes it on GET until the next draft PUT rewrites it; the client reads
    # only `streaming` from it.
    long_response: StrictBool | None = Field(default=None, exclude=True)


class DraftUpdate(BaseModel):
    draft: str | None = None
    composer_prefs: ComposerPrefs | None = None
    # The client's last-saved draft ("" = none): a stored draft that is
    # neither this nor the new one is another device's, and is not written over.
    seen: StrictStr | None = Field(default=None, max_length=DRAFT_MAX_CHARS)

    @field_validator("draft")
    @classmethod
    def _draft_bounds(cls, value: str | None) -> str | None:
        if value is not None and len(value) > DRAFT_MAX_CHARS:
            raise ValueError(f"draft must be at most {DRAFT_MAX_CHARS} characters")
        return value


def _conversation_out(row: aiosqlite.Row | dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "endpoint_id": row["endpoint_id"],
        "model": row["model"],
        "title": row["title"],
        "system_prompt_name": row["system_prompt_name"],
        "project_id": _row_field(row, "project_id"),
        "project_number": _row_field(row, "project_number"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _message_out(
    row: aiosqlite.Row | dict[str, Any],
    attachment_rows: Iterable[aiosqlite.Row | dict[str, Any]] = (),
    change: dict[str, Any] | None = None,
    *,
    carried: Sequence[mail.Piece] = (),
    sent: mail.Piece | None = None,
    answers: Sequence[mail.Piece] = (),
    left_waiting: Sequence[mail.Piece] = (),
    proposal: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A stored row on the wire. A turn's user start row adds ``origin``
    (``"user"``, or ``"auto"`` for an automatic turn's empty start row) and
    ``mail``, the pieces it carried in the order its model saw them
    (``mail.wire``: text clipped), ``answers``, the answers the turn sent
    back to the chats that asked, and ``left_waiting``, the requests this
    chat is answering that wait on requests the turn sent; a tool row adds
    ``sent``, the piece its send_message call stored, as it stands now
    (null when none), ``proposal`` (``_tool_proposals``; null when none)
    and ``proposal_duplicate``, true on a write answered as proposed already
    (its proposal null). Every row carries ``turn_end`` (how a kept turn
    ended, on its last row; else null); an assistant row ``finish_reason``
    (``length``, ``content_filter`` or ``cut``; null for a normal end)."""
    out = {
        "id": row["id"],
        "role": row["role"],
        "content": row["content"],
        "reasoning": row["reasoning"],
        "reasoning_enabled": bool(row["reasoning_enabled"]),
        "reasoning_level": row["reasoning_level"],
        "streamed": bool(row["streamed"]),
        "long_response": bool(row["long_response"]),
        "prompt_tokens": row["prompt_tokens"],
        "created_at": row["created_at"],
        "attachments": attachments.rows_out(attachment_rows),
        "turn_id": _row_field(row, "turn_id"),
        "tool_calls": _wire_calls(_stored_calls(_row_field(row, "tool_calls"))),
        "tool_call_id": _row_field(row, "tool_call_id"),
        "tool_name": _row_field(row, "tool_name"),
        "tool_status": _row_field(row, "tool_status"),
        "tool_summary": _row_field(row, "tool_summary"),
        "turn_end": _row_field(row, "turn_end"),
        "copied": bool(_row_field(row, "copied_from")),
    }
    if _row_field(row, "copied_model") is not None:
        out["copied_model"] = row["copied_model"]
    if row["role"] == "assistant":
        out["finish_reason"] = _row_field(row, "finish_reason")
    if row["role"] == "tool":
        # Tool results ride every refetch for good (compaction deletes no
        # row): a preview here, the whole text from GET …/messages/{id}.
        content = str(row["content"])
        out["content"] = content[: tools.TOOL_PREVIEW_CHARS]
        out["content_chars"] = len(content)
        out["change"] = change
        out["sent"] = mail.wire(sent) if sent is not None else None
        out["proposal"] = proposal
        out["proposal_duplicate"] = (
            proposal is None
            and _row_field(row, "tool_name") in tools.WRITE_TOOL_NAMES
            and _row_field(row, "tool_summary") == tools.RELAYED_DUPLICATE_SUMMARY
        )
    elif row["role"] == "user" and turns.starts_turn(row):
        out["origin"] = AUTO if _row_field(row, "origin") == AUTO else "user"
        out["mail"] = [mail.wire(piece) for piece in carried]
        out["answers"] = [mail.wire(piece) for piece in answers]
        out["left_waiting"] = [mail.wire(piece) for piece in left_waiting]
    return out


def _dropped_of(outcome: Mapping[str, Any] | None) -> dict[str, Any]:
    """A terminal's rollback fields, for the buffered response: the
    ``attachments`` handed back, the ``dropped_attachments``, and what taking
    the reply back did to its files (``files``) or that it couldn't
    (``files_pending``)."""
    outcome = outcome or {}
    out: dict[str, Any] = {}
    if outcome.get("attachments"):
        out["attachments"] = outcome["attachments"]
    if outcome.get("dropped_attachments"):
        out["dropped_attachments"] = outcome["dropped_attachments"]
    if outcome.get("files"):
        out["files"] = outcome["files"]
    if outcome.get("files_pending"):
        out["files_pending"] = True
    return out


def _in_flight(conversation_id: str) -> bool:
    generation = hub.get(conversation_id)
    return generation is not None and not generation.done


def _holder_for(generation: Generation) -> dict[str, Any] | None:
    """``feed.holder_for``, titled only where this request may read titles."""
    project_id = generation.project_id
    titled = not codec.is_encrypted(project_id) or keyring.has_key(project_id or "")
    return holder_for(generation.holder, titled=titled)


def _held_by(generation: Generation) -> HTTPException:
    """The 409 for a send or Compact that finds the conversation held:
    ``automatic_busy`` with the running generation's id, whom it is for
    (``for``, with its ``kind``) and its ``work`` when an automatic reply
    holds it, else ``already_generating``."""
    if generation.origin == AUTO:
        return HTTPException(
            status_code=409,
            detail={
                "error": "automatic_busy",
                "generation_id": generation.id,
                "for": _holder_for(generation),
                "work": (generation.holder or {}).get("kind"),
            },
        )
    return HTTPException(status_code=409, detail={"error": "already_generating"})


def _already_sent(conversation_id: str, send_id: str | None) -> None:
    """409 ``already_sent`` for a send this process has seen: a browser
    repeats a POST whose connection dropped, and a person's own retry has an
    id of its own."""
    state = hub.send_state(conversation_id, send_id)
    if state is not None:
        raise HTTPException(status_code=409, detail={"error": "already_sent", "state": state})


async def _claim_preflight(conversation_id: str, send_id: str | None = None) -> Preflight:
    """A person's send or Compact takes the conversation's pre-flight. An
    automatic reply that has written nothing gives way first
    (``hub.preempt``); whatever else holds it refuses the request
    (``_held_by``). The last check and the registration are one synchronous
    step, after the last await, and the registration stops every automatic
    pre-flight here (``hub.begin_user_preflight``), so no automatic turn can
    start between this check and the person's own ``hub.start``."""
    _already_sent(conversation_id, send_id)
    if _in_flight(conversation_id):
        await hub.preempt(conversation_id)
    generation = hub.get(conversation_id)
    if generation is not None and not generation.done:
        raise _held_by(generation)
    return hub.begin_user_preflight(conversation_id, send_id=send_id)


async def _compaction_plan(
    conn: aiosqlite.Connection,
    conversation: aiosqlite.Row,
    settings_row: aiosqlite.Row | Mapping[str, Any],
    message_rows: Sequence[aiosqlite.Row],
    summary: tuple[str, str] | None,
    data_dir: Path,
    *,
    usage: bool,
    build_request: bool = False,
    collect: list[Any] | None = None,
    omit_turn: str | None = None,
) -> tuple[compaction.Plan, dict[str, Any] | None, int]:
    """What Compact would do now (M5.3, ``compaction.plan``) and, with
    ``build_request``, the kwargs the compact task assembles the chosen
    rung's summarization request with (M8.9: assembled there, under the send
    gate, not here — the real assembly reads every image) plus the stored
    image bytes that request will carry. Sizes every
    available rung's request and kept tail by the estimate (the measured
    prefix covers the tail these requests exclude, so it cannot be used
    here); ``fits_now`` — whether the conversation could still send — is
    the meter's reckoning. Shared by the detail (the menu's state, the
    confirmation's wording) and the compact route (which runs exactly what
    the detail showed). ``collect`` receives the request's project-file
    image rows (``_assemble_history``'s); ``omit_turn`` is the detail's
    running turn (``message_rows`` already without it). The mail waiting to
    ride the next turn is counted with the next turn's allowance, in
    ``fits_now`` and in what the result must leave room for, so Compact is
    offered when that mail wouldn't fit; a covered turn that carried mail
    adds the mail clause to the instruction (the requests' when one carried
    a request), and so does one the active summary covers: a recompaction
    re-summarizes that summary."""
    config = reasoning.config_from_row(settings_row)
    reserved = _reserved(settings_row)
    context_length = int(settings_row["context_length"])
    room = context_length - reserved
    # Every send after the compaction carries the tools block, so the plan
    # counts it: in "fits now" and in the result's system part.
    offered = tools.offered(conversation, settings_row, usage=usage)
    reckoned = tools.reckoned_tokens(offered)
    # The summary request goes to the chat's own model: its picture cost.
    picture_tokens = attachments.picture_cost(settings_row)
    common: dict[str, Any] = {
        "vision": bool(settings_row["vision"]),
        "system_prompt": fork.system_prompt(conversation),
        "resend_reasoning": config.resend_reasoning,
        "summary": summary,
        "estimate_only": True,
        "omit_turn": omit_turn,
        "picture_tokens": picture_tokens,
        "pictures": tools.pictures_offered(conversation, settings_row),
        "writes": tools.writes_offered(conversation, settings_row, usage=usage),
    }
    layout = Layout()
    whole, _, _ = await _assemble_history(
        conn,
        conversation["id"],
        data_dir,
        **common,
        flatten_tools=offered is None,
        layout=layout,
    )
    measured = _measured_prompt_tokens(
        conversation,
        message_rows,
        summary,
        offered=offered,
        resend_reasoning=config.resend_reasoning,
        flatten=offered is None,
        flat_turns=layout.flat_turns,
    )
    # "Fits" with a normal next turn's allowance and all the mail waiting to
    # ride it — the allowance the plan's result ceiling holds back too, with
    # as much of that mail as a rung can hold, so the two agree on what
    # "still sends" means (the payload alone fitting is not enough: the send
    # adds the turn) and mail that could never fit offers Compact without
    # blocking it.
    mail_runs = mail.run_tokens(await mail.waiting(conn, conversation["id"]))
    fits_now = (
        upstream.prompt_size(
            whole, measured, reckoned, layout.tail_tokens, picture_tokens=picture_tokens
        )
        + compaction.NEXT_TURN_ALLOWANCE_TOKENS
        + (mail_runs[-1] if mail_runs else 0)
        <= room
    )
    carried = await mail.carried_by(conn, conversation["id"])
    # The result ceiling's system part is the PROMPT alone: the new summary
    # REPLACES the old block, so counting the old one would understate every
    # recompaction's budget.
    prompt_only = compaction.system_content(fork.system_prompt(conversation), None)
    system_tokens = reckoned + (
        upstream.est_prompt_tokens([{"role": "system", "content": prompt_only}])
        if prompt_only is not None
        else 0
    )
    current_cutoff = summary[1] if summary else None
    kept_rows = _kept_rows(message_rows, summary)
    summarized, _ = compaction.split_at_cutoff(message_rows, current_cutoff)
    inherited = [piece for row in summarized for piece in carried.get(row["id"], ())]
    rungs: list[compaction.Rung] = []
    instructions: dict[str, str] = {}
    for kept in compaction.LADDER:
        cutoff_id = compaction.cutoff_for(message_rows, kept, current_cutoff)
        if cutoff_id is None:
            continue
        index = next(i for i, row in enumerate(kept_rows) if row["id"] == cutoff_id)
        covered = kept_rows[: index + 1]
        instructions[cutoff_id] = compaction.summary_instruction(
            used_tools=any(row["role"] == "tool" for row in covered),
            saw_pictures=any(
                row["role"] == "tool" and _row_field(row, "tool_name") == tools.VIEW_FILE
                for row in covered
            ),
            carried_mail=bool(inherited) or any(row["id"] in carried for row in covered),
            carried_requests=any(
                piece.kind == mail.REQUEST
                for row in [*summarized, *covered]
                for piece in carried.get(row["id"], ())
            ),
        )
        request_messages, _, _ = await _assemble_history(
            conn,
            conversation["id"],
            data_dir,
            new_turn={"role": "user", "content": instructions[cutoff_id]},
            until_message_id=cutoff_id,
            flatten_tools=True,
            **common,
        )
        # The kept tail as a later send carries it: everything in the
        # would-be payload after the message carrying the cutoff row.
        tail_tokens = upstream.est_prompt_tokens(
            whole[layout.positions[cutoff_id] + 1 :], picture_tokens=picture_tokens
        )
        request_tokens = upstream.est_prompt_tokens(request_messages, picture_tokens=picture_tokens)
        rungs.append(compaction.Rung(kept, cutoff_id, request_tokens, tail_tokens))
    chosen = compaction.plan(
        rungs,
        room=room,
        cap=int(settings_row["max_output_tokens"]),
        margin=upstream.CLAMP_MARGIN_TOKENS,
        context_length=context_length,
        system_tokens=system_tokens,
        fits_now=fits_now,
        has_summary=summary is not None,
        mail_runs=mail_runs,
    )
    if chosen.cutoff_id is None or not build_request:
        return chosen, None, 0
    # The request that goes upstream is the REAL assembly — attachments read,
    # image data included — sized above by its estimate-only twin, which must
    # never be the list that goes on the wire: it carries filler in place of
    # text attachments and empty image URLs. The task assembles it under the
    # send gate; here only its kwargs and its weight (from the rows).
    request_kwargs: dict[str, Any] = {
        "new_turn": {"role": "user", "content": instructions[chosen.cutoff_id]},
        "until_message_id": chosen.cutoff_id,
        "flatten_tools": True,
        **common,
        "estimate_only": False,
    }
    _, _, image_bytes = await _assemble_history(
        conn,
        conversation["id"],
        data_dir,
        **{**request_kwargs, "estimate_only": True},
        collect=collect,
    )
    return chosen, request_kwargs, image_bytes


def _kept_rows(
    message_rows: Sequence[aiosqlite.Row], summary: tuple[str, str] | None
) -> list[Mapping[str, Any]]:
    """The stored rows a send still carries: everything after the active
    summary's cutoff, or all of them."""
    if summary is None:
        return list(message_rows)
    _, kept = compaction.split_at_cutoff(message_rows, summary[1])
    return kept


def _stream_guard(project_id: str | None) -> Callable[[], bool] | None:
    """An encrypted project's stream: 423 now without this browser's unlock,
    and a check that ends the stream once that unlock is gone (Lock, expiry);
    the reply itself goes on."""
    if not codec.is_encrypted(project_id):
        return None
    assert project_id is not None
    keyring.key_for(project_id)
    return keyring.still_unlocked(project_id)


async def _sse_frames(
    generation: Generation, start: int = 0, unlocked: Callable[[], bool] | None = None
) -> AsyncIterator[str]:
    # data: is the payload the client parses; event: mirrors its type for
    # anything speaking native EventSource; id: is the generation and the
    # event's index, which a reattach names to resume after it. json.dumps
    # never emits newlines, so one data: line per frame holds.
    # A quiet stream says so every PING_S: a page that hears nothing for longer
    # knows its connection is gone, which a phone or a proxy never tells it.
    # The first ping, at once, says that this server does.
    index = start
    events = generation.subscribe(start)

    async def upcoming() -> dict[str, Any] | None:
        return await anext(events, None)

    waiting = asyncio.create_task(upcoming())
    try:
        yield ": ping\n\n"
        while True:
            quiet = not (await asyncio.wait({waiting}, timeout=PING_S))[0]
            if unlocked is not None and not unlocked():
                return
            if quiet:
                yield ": ping\n\n"
                continue
            event = waiting.result()
            if event is None:
                return
            frame = f"id: {generation.id}:{index}\nevent: {event['type']}\n"
            yield f"{frame}data: {json.dumps(event)}\n\n"
            index += 1
            waiting = asyncio.create_task(upcoming())
    finally:
        waiting.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiting
        await events.aclose()


def resume_start(generation: Generation, after: str | None) -> int:
    """Where a reattach naming ``after`` (an SSE id, ``<generation>:<index>``)
    picks up: the event after it, when it names this generation and an event
    it has buffered; otherwise the start, as for a client that names none."""
    if after is None:
        return 0
    generation_id, _, index = after.partition(":")
    if generation_id != generation.id or not (index.isascii() and index.isdecimal()):
        return 0
    following = int(index) + 1
    return following if following <= len(generation.events) else 0


async def _sse_single(event: dict[str, Any]) -> AsyncIterator[str]:
    yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"


async def owned_conversation(
    conversation_id: str,
    identity: Identity,
    db: aiosqlite.Connection,
) -> aiosqlite.Row:
    """THE shared uid-scoping helper: fetch a conversation row owned by
    ``identity.uid`` or raise ``HTTPException(404)``. Every /conversations/{id}
    route resolves the row through this (by way of ``usable_conversation``)
    — never through an unfiltered query."""
    cursor = await db.execute(
        "SELECT * FROM conversations WHERE id = ? AND user_uid = ?",
        (conversation_id, identity.uid),
    )
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    return row


async def usable_conversation(
    conversation_id: str,
    identity: Identity,
    db: aiosqlite.Connection,
    *,
    keyless: bool = False,
) -> aiosqlite.Row:
    """``owned_conversation``, then Project Mode: a project chat is 403
    ``project_mode_off`` while it is off. Ownership first, so another user's
    project chat stays a plain 404."""
    row = await owned_conversation(conversation_id, identity, db)
    if row["project_id"] is not None and not await modes.project_on(db):
        raise modes.refusal()
    if not keyless and codec.is_encrypted(row["project_id"]):
        keyring.key_for(row["project_id"])
    return row


@router.get("/conversations")
async def list_conversations(
    identity: CurrentUser,
    db: DbConnection,
) -> list[dict[str, Any]]:
    """Own Simple chats (no project — a project's chats are listed under
    ``/api/projects/{id}/conversations``), most recently updated first.

    Response: ``[{id, endpoint_id, model, title, system_prompt_name,
    project_id, project_number, created_at, updated_at}]`` —
    ``system_prompt_name`` is null without a snapshot; the text itself is on
    the detail only. ``project_id`` and ``project_number`` are null here.
    """
    cursor = await db.execute(
        "SELECT * FROM conversations WHERE user_uid = ? AND project_id IS NULL"
        " ORDER BY updated_at DESC, rowid DESC",
        (identity.uid,),
    )
    return [_conversation_out(row) for row in await cursor.fetchall()]


@router.post("/conversations", status_code=201)
async def create_conversation(
    body: ConversationCreate,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Create a conversation pinned to ``(endpoint_id, model)`` — immutable for
    its lifetime, no mid-conversation switching — and, M3, to the optional
    ``system_prompt: {name, body}`` snapshot, immutable the same way (no
    route changes it; editing or deleting the library row it came from
    changes nothing here).

    422 if the pair has no ENABLED model_settings row, or the snapshot is
    outside the library bounds (``PromptIn``). An optional ``title``
    (stripped, at most ``TITLE_MAX_CHARS``) is kept as typed; blank or
    omitted starts at ``NEW_CONVERSATION_TITLE`` for the first send to
    replace. An optional ``project_id`` creates the chat in that project
    (the requester's own, 404 otherwise), fixed for its lifetime, with the
    project's next chat number — handed out in the insert's transaction and
    never reused; 403 ``project_mode_off`` while Project Mode is off, before
    any other check. A project chat is otherwise a Simple chat: its system
    message is its own pinned prompt. Response: the conversation as in
    ``list_conversations`` (ids are uuid4 hex; timestamps UTC ISO-8601).
    """
    if body.project_id is not None and not await modes.project_on(db):
        raise modes.refusal()
    cursor = await db.execute(
        "SELECT 1 FROM model_settings WHERE endpoint_id = ? AND model = ? AND enabled = 1",
        (body.endpoint_id, body.model),
    )
    if await cursor.fetchone() is None:
        raise HTTPException(status_code=422, detail="model is not enabled on this endpoint")
    now = _now()
    prompt = body.system_prompt
    number: int | None = None
    if body.project_id is not None:
        cursor = await db.execute(
            "UPDATE projects SET next_chat_number = next_chat_number + 1"
            " WHERE id = ? AND owner_uid = ? RETURNING next_chat_number - 1 AS number",
            (body.project_id, identity.uid),
        )
        row = await cursor.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="project not found")
        number = int(row["number"])
    conversation = {
        "id": uuid4().hex,
        "endpoint_id": body.endpoint_id,
        "model": body.model,
        "title": body.title or NEW_CONVERSATION_TITLE,
        "system_prompt_name": prompt.name if prompt is not None else None,
        "project_id": body.project_id,
        "project_number": number,
        "created_at": now,
        "updated_at": now,
    }
    await db.execute(
        "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, title_origin,"
        " system_prompt, system_prompt_name, project_id, project_number, draft, created_at,"
        " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            conversation["id"],
            identity.uid,
            conversation["endpoint_id"],
            conversation["model"],
            codec.seal(body.project_id, conversation["title"]),
            "user" if body.title else "auto",
            codec.seal(body.project_id, prompt.body if prompt is not None else None),
            codec.seal(body.project_id, conversation["system_prompt_name"]),
            body.project_id,
            number,
            codec.seal(body.project_id, body.draft),
            now,
            now,
        ),
    )
    await db.commit()
    return _conversation_out(conversation)


class ForkCreate(BaseModel):
    at_message_id: str
    endpoint_id: str
    model: str
    # None or blank: the source's title with " (fork)".
    title: str | None = None
    # Too long for the target as a whole: start from the newest turns that fit.
    leave_out_oldest: bool = False

    @field_validator("title")
    @classmethod
    def _title_bounds(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if len(value) > TITLE_MAX_CHARS:
            raise ValueError(f"title must be at most {TITLE_MAX_CHARS} characters")
        return value or None


FORK_SUFFIX = " (fork)"


def _fork_title(title: str) -> str:
    room = TITLE_MAX_CHARS - len(FORK_SUFFIX)
    base = title if len(title) <= room else title[: room - 1].rstrip() + "…"
    return base + FORK_SUFFIX


def _fork_refusal(refused: fork.ForkRefused) -> HTTPException:
    return HTTPException(
        status_code=refused.status, detail={"error": refused.code, "message": refused.message}
    )


async def _fork_fit(
    db: aiosqlite.Connection,
    fork_id: str,
    settings_row: aiosqlite.Row,
    endpoint_row: aiosqlite.Row,
    data_dir: Path,
    *,
    draft: str,
    source_summary: str | None,
    source_number: int | None,
    source_title: str,
) -> dict[str, Any]:
    """Whether the fork, as inserted (uncommitted), could send its first
    turn on the target: the meter's reckoning (``_context_out``, the send
    gate's arithmetic) plus the draft. When it can't, the earliest seam
    that leaves out its oldest turns and fits (fit only grows with the seam,
    so bisected), never one that leaves out the last turn."""
    async with db.execute("SELECT * FROM conversations WHERE id = ?", (fork_id,)) as cursor:
        conversation = dict(await cursor.fetchone())
    async with db.execute(
        f"SELECT {_METER_COLUMNS} FROM messages WHERE conversation_id = ?"
        " ORDER BY created_at, rowid",
        (fork_id,),
    ) as cursor:
        rows = await cursor.fetchall()
    usage = bool(endpoint_row["send_include_usage"])
    draft_tokens = (
        upstream.est_prompt_tokens([{"role": "user", "content": draft}]) if draft else 0
    )
    room = int(settings_row["context_length"]) - _reserved(settings_row)

    async def size(conv: Mapping[str, Any], summary: tuple[str, str] | None) -> int:
        context = await _context_out(db, conv, settings_row, rows, summary, data_dir, usage=usage)
        return int(context["measured"] or 0) + int(context["added_estimate"]) + draft_tokens

    summary = _active_summary(conversation, rows)
    estimate = await size(conversation, summary)
    out: dict[str, Any] = {
        "fits": estimate <= room,
        "estimate": estimate,
        "room": room,
        "context_length": int(settings_row["context_length"]),
        "reserved": _reserved(settings_row),
        "leave_out": None,
    }
    if out["fits"]:
        return out
    turns = fork.group_turns(rows)
    first = 0
    if summary is not None:
        first = next(
            (i + 1 for i, turn in enumerate(turns) if any(r["id"] == summary[1] for r in turn)), 0
        )
    seamed = {**conversation, "summary_created_at": _now()}

    def candidate(index: int) -> tuple[str, str]:
        text = fork.left_out_summary(
            source_summary, index - first + 1, source_number, source_title
        )
        return text, str(turns[index][-1]["id"])

    low, high = first, len(turns) - 2
    best: tuple[int, int] | None = None
    while low <= high:
        middle = (low + high) // 2
        reckoned = await size(seamed, candidate(middle))
        if reckoned <= room:
            best = (middle, reckoned)
            high = middle - 1
        else:
            low = middle + 1
    if best is not None:
        index, reckoned = best
        text, cutoff = candidate(index)
        out["leave_out"] = {
            "left_out": index - first + 1,
            "kept": len(turns) - index - 1,
            "estimate": reckoned,
            "summary": text,
            "cutoff_id": cutoff,
        }
    return out


@router.post("/conversations/{conversation_id}/fork")
async def fork_conversation(
    conversation_id: str,
    body: ForkCreate,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
    check: bool = False,
) -> JSONResponse:
    """M18: a new chat holding copies of this chat's whole turns up to
    ``at_message_id`` (through its turn; before it, with its text as the
    draft, when it is a person's message), on ``(endpoint_id, model)`` —
    any enabled model; changing model is only ever done this way. Same
    project, the next chat number, the source untouched (``fork``).

    ``check``: a dry run — the same copy and reckoning in a transaction
    rolled back, no file made, 200 with the fit (``fits``, ``estimate``,
    ``room``, ``leave_out``: the seam that would fit, or null) and the
    dialog's notices. Otherwise 201 with the new chat, or 422 ``too_long``
    (with the numbers and ``can_leave_out``) when it can't send its first
    turn and ``leave_out_oldest`` wasn't asked or can't help; 409
    ``unfinished`` / ``changed``; 422 ``bad_point`` / ``model_unavailable``;
    507 ``low_disk``."""
    source = await usable_conversation(conversation_id, identity, db)
    async with db.execute(
        "SELECT ms.* FROM model_settings ms JOIN endpoints e ON e.id = ms.endpoint_id"
        " WHERE ms.endpoint_id = ? AND ms.model = ? AND ms.enabled = 1 AND e.removed_at IS NULL",
        (body.endpoint_id, body.model),
    ) as cursor:
        settings_row = await cursor.fetchone()
    async with db.execute(
        "SELECT * FROM endpoints WHERE id = ? AND removed_at IS NULL", (body.endpoint_id,)
    ) as cursor:
        endpoint_row = await cursor.fetchone()
    if settings_row is None or endpoint_row is None:
        raise HTTPException(
            status_code=422,
            detail={"error": "model_unavailable", "message": "That model isn't available"},
        )
    same_model = (source["endpoint_id"], source["model"]) == (body.endpoint_id, body.model)
    try:
        point = fork.resolve(await fork.source_rows(db, source["id"]), body.at_message_id)
    except fork.ForkRefused as refused:
        raise _fork_refusal(refused) from None
    if point.draft:
        async with db.execute(
            "SELECT COUNT(*) FROM attachments WHERE message_id = ?", (body.at_message_id,)
        ) as cursor:
            point.draft_attachments = int((await cursor.fetchone())[0])
    copied_ids = [row["id"] for row in point.rows]
    planned = await fork.plan_links(db, identity.uid, copied_ids)
    data_dir = request.app.state.settings.data_dir
    made: list[str] = []
    if not check:
        stored = sum(int(row["size"] or 0) for row, _, path in planned if path)
        caps = await limits.in_force(db, request.app.state.settings)
        if stored and not filestore.disk_ok(
            data_dir,
            request.app.state.store_uploads,
            caps["min_free_disk_mb"] * filestore.MIB,
            extra=stored,
        ):
            raise HTTPException(
                status_code=507,
                detail={"error": "low_disk", "message": filestore.LOW_DISK_MESSAGE},
            )
        made = await asyncio.to_thread(fork.make_links, data_dir, planned)
    committed = False
    try:
        await db.execute("BEGIN IMMEDIATE")
        try:
            again = fork.resolve(await fork.source_rows(db, source["id"]), body.at_message_id)
            if [row["id"] for row in again.rows] != copied_ids:
                raise fork.ForkRefused(409, "changed", "The chat changed meanwhile; try again")
            marks = ",".join("?" * len(copied_ids))
            linked: set[str] = set()
            if copied_ids:
                async with db.execute(
                    f"SELECT id FROM attachments WHERE message_id IN ({marks})", copied_ids
                ) as cursor:
                    linked = {row["id"] for row in await cursor.fetchall()}
            if linked != {row["id"] for row, _, _ in planned}:
                raise fork.ForkRefused(409, "changed", "The chat changed meanwhile; try again")
            number: int | None = None
            if source["project_id"] is not None:
                async with db.execute(
                    "UPDATE projects SET next_chat_number = next_chat_number + 1"
                    " WHERE id = ? AND owner_uid = ? RETURNING next_chat_number - 1 AS number",
                    (source["project_id"], identity.uid),
                ) as cursor:
                    numbered = await cursor.fetchone()
                if numbered is None:
                    raise fork.ForkRefused(404, "project_not_found", "project not found")
                number = int(numbered["number"])
            start_ids = [str(row["turn_id"]) for row in point.rows if row["turn_id"] == row["id"]]
            open_sent, open_received = await mail.fork_open_mail(db, source["id"], start_ids)
            if any(row["copied_from"] for row in point.rows):
                open_sent = open_sent or bool(source["fork_note_sent"])
                open_received = open_received or bool(source["fork_note_received"])
            now = _now()
            conversation = {
                "id": uuid4().hex,
                "endpoint_id": body.endpoint_id,
                "model": body.model,
                "title": body.title or _fork_title(str(source["title"])),
                "created_at": now,
                "updated_at": now,
                "draft": point.draft[:DRAFT_MAX_CHARS],
                "summary": None,
                "summary_upto_message_id": None,
                "summary_created_at": None,
                "title_origin": "user",
                "project_number": number,
                "forked_from": source["id"],
                "forked_from_number": source["project_number"],
                "forked_from_title": source["title"],
                "forked_at": now,
                "fork_note_sent": int(open_sent),
                "fork_note_received": int(open_received),
            }
            copied = await fork.copy(
                db, source, point, planned, conversation, same_model=same_model
            )
            applied = _active_summary(source, point.rows)
            source_summary: str | None = None
            if applied is not None and applied[1] in copied.row_map:
                source_summary = applied[0]
                await db.execute(
                    "UPDATE conversations SET summary = ?, summary_upto_message_id = ?,"
                    " summary_created_at = ? WHERE id = ?",
                    (
                        codec.seal(source["project_id"], applied[0]),
                        copied.row_map[applied[1]],
                        source["summary_created_at"],
                        copied.fork_id,
                    ),
                )
            fit = await _fork_fit(
                db,
                copied.fork_id,
                settings_row,
                endpoint_row,
                data_dir,
                draft=conversation["draft"],
                source_summary=source_summary,
                source_number=source["project_number"],
                source_title=str(source["title"]),
            )
            leave_out = fit["leave_out"]
            if check:
                await db.rollback()
                return JSONResponse(
                    {
                        **{k: v for k, v in fit.items() if k != "leave_out"},
                        "leave_out": (
                            {k: leave_out[k] for k in ("left_out", "kept", "estimate")}
                            if leave_out
                            else None
                        ),
                        "copied_turns": len(point.turns),
                        "draft_attachments": point.draft_attachments,
                        "other_endpoint": (
                            None
                            if body.endpoint_id == source["endpoint_id"]
                            else {"id": endpoint_row["id"], "name": endpoint_row["name"]}
                        ),
                        "replays_reasoning": bool(
                            not same_model
                            and point.rows
                            and reasoning.config_from_row(settings_row).resend_reasoning
                        ),
                    }
                )
            if not fit["fits"]:
                if leave_out is None or not body.leave_out_oldest:
                    raise fork.ForkRefused(422, "too_long", "Too long for that model")
                await db.execute(
                    "UPDATE conversations SET summary = ?, summary_upto_message_id = ?,"
                    " summary_created_at = ? WHERE id = ?",
                    (
                        codec.seal(source["project_id"], leave_out["summary"]),
                        leave_out["cutoff_id"],
                        _now(),
                        copied.fork_id,
                    ),
                )
            await db.commit()
            committed = True
        except BaseException:
            if db.in_transaction:
                await db.rollback()
            raise
    except fork.ForkRefused as refused:
        if refused.code == "too_long":
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "too_long",
                    "message": refused.message,
                    **{k: fit[k] for k in ("estimate", "room", "context_length", "reserved")},
                    "can_leave_out": fit["leave_out"] is not None,
                },
            ) from None
        raise _fork_refusal(refused) from None
    finally:
        if not committed and made:
            await asyncio.to_thread(attachments.delete_files, data_dir, made)
    logger.info(
        "fork: %s -> %s rows=%d attachments=%d mail=%d model_changed=%s",
        source["id"],
        copied.fork_id,
        len(copied.row_map),
        copied.attachments,
        copied.mail,
        not same_model,
    )
    async with db.execute("SELECT * FROM conversations WHERE id = ?", (copied.fork_id,)) as cursor:
        row = await cursor.fetchone()
    return JSONResponse(_conversation_out(row), status_code=201)


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Conversation metadata plus full message history (owner only, 404 otherwise).

    Response: ``{id, endpoint_id, model, title, system_prompt_name,
    system_prompt, created_at, updated_at, draft,
    composer_prefs, vision, reasoning, reasoning_level,
    reasoning_level_stale, generating, generating_since?, messages: [{id,
    role, content, reasoning, reasoning_enabled, reasoning_level, streamed,
    long_response, created_at, attachments: [{id, kind, filename, mime,
    size}]}]}`` with messages in chronological order and each message's
    attachments in upload order (one batched query, not one per message).
    ``system_prompt`` is the snapshot text exactly as sent upstream,
    null when none. ``vision`` is the pinned model row's flag — false once
    the row is gone — gating the composer's image button;
    ``picture_tokens`` what one picture counts for on that model
    (``attachments.picture_cost``: the fixed estimate once the row is
    gone). ``reasoning``
    is the row's ``{shape, levels, default}`` — the composer control
    — null once the row is gone; ``reasoning_level`` the EFFECTIVE level:
    the stored ``composer_prefs.reasoning_level`` when it is one of the
    row's levels, else the row's default (null with the row) — with
    ``reasoning_level_stale`` true when a stored id was overridden (a
    pre-M3.5 row, or a row the wizard reclassified) so the client can say
    so once. ``draft`` is the server-synced composer draft (null = none);
    ``composer_prefs`` the saved per-conversation composer state (null =
    never saved), served as stored. ``generating`` is live server-side
    state — true while a generation runs for this conversation; it drives
    the cross-device generating indicator and tells the client to reattach
    (``GET …/stream``). While generating (and ONLY then) ``generating_since``
    carries the generation start as ISO-8601 UTC — the server-anchored
    elapsed timer; reattaching clients fetch this detail first, so the SSE
    vocabulary is unchanged for them. ``generating_kind`` says which
    kind holds the slot — ``"send"``, ``"compaction"`` or ``"automatic"``
    (a turn the app started to answer another chat, or to carry on from
    their answers) — null when idle; ``generation_id`` names it (what a
    Stop may name), and ``generating_for`` is, for an automatic one, whom
    it is for: ``{id, number, title, kind}`` — the chat whose question it
    answers (``kind`` ``answering``) or whose answer it reads
    (``continuing``) — null otherwise. ``automatic`` is null, or
    ``{queued: true, cause}`` while automatic work waits for this chat:
    ``cause`` ``project`` (another automatic reply runs in its project),
    ``server`` (the server's limit is reached), ``held`` (that limit is 0:
    every automatic reply is on hold, one already running aside) or null
    (this chat is busy, or a turn just ended here).

    Each message carries ``prompt_tokens`` (the engine's count for the
    request that produced an assistant reply; null on user rows, pre-M4
    rows and when usage never arrived), ``turn_id`` (the id of the row that
    started its turn — a user row's own; null only for rows before any user
    row) and the tool fields, null on other rows: ``tool_calls`` (a step
    row's ``[{id, name, arguments, raw_arguments?, arguments_chars?}]`` — a
    write call's ``arguments`` clipped to ``tools.TOOL_PREVIEW_CHARS`` with
    ``arguments_chars`` the whole length; ``GET …/messages/{id}`` serves
    them whole), ``tool_call_id``, ``tool_name``, ``tool_status`` (``ok`` |
    ``error`` | ``deferred`` — a call after a write in its step, not run)
    and ``tool_summary`` (a tool row's). A write tool row's ``change`` is the
    version it wrote — ``{file_id, path, version_id, number,
    parent_version_id, turn_base_version_id, action, latest_number, gone,
    version_gone, undone}`` (``path`` as it is now; ``gone``: the file was
    deleted; ``version_gone``: that version was) — null on any other tool
    row, or once that version is no more. A tool row's ``content`` is its
    first ``tools.TOOL_PREVIEW_CHARS`` characters, with ``content_chars``
    the whole length (``GET …/messages/{id}`` serves the rest); its
    ``attachments`` are the pictures a ``view_file`` call showed, each with
    ``origin: "tool"`` — an image row, or a PDF's document row (with
    ``page_total``, the file's page count) and one row per page shown under
    its real number — served by ``GET /api/attachments/{id}`` like any. While a send is
    running, its turn's rows but the first are left out — the stream owns
    them — and so are they from ``context`` and ``compact``. ``context`` is
    the meter's input (``_context_out``: ``{context_length, max_output_tokens,
    reserved, measured, added_estimate, source}`` — ``reserved`` is the cap plus
    the clamp margin, what every gate holds back, M5.2), null
    once the row is gone; ``summary`` is ``{text, upto_message_id,
    created_at}`` while a compaction applies (``_active_summary``), else
    null. ``compact`` is ``{kept_exchanges, cutoff_id, blocked}``
    — what Compact would do now (``compaction.plan``): ``blocked`` null
    when it may run, with the rung's kept-exchange count (2 normally; 1 or
    0 only when the rung above would leave a result that does not fit) and
    cutoff; else ``too_short`` / ``unchanged`` / ``no_room``; null without a
    settings row.

    ``project`` is ``{id, name, number}`` for a project chat, null for a
    Simple chat. ``tools`` is the tools list the next request will carry,
    exactly as sent (``tools.offered``: a project chat whose model has
    ``tools``, with the write and message tools where its endpoint reports
    usage), else null; ``tools_changed`` is ``gained`` / ``lost`` /
    ``changed`` when the latest reply's request carried a different one (the
    next reply re-reads the conversation) — ``messaging`` when the message
    tools are all that is new — else null.

    Mail: a start row carries ``origin``, ``mail`` (the pieces it
    carried), ``answers`` and ``left_waiting``, and a tool row ``sent``
    (``_message_out``); ``waiting_mail`` lists the notes, answers and
    notices waiting to go with the next message, in arrival order
    (``mail.wire``; empty when none), and ``context.waiting_mail_estimate``
    what they would add. ``inbox`` lists the requests waiting here for the
    user to Answer or Dismiss (any hold), and those dismissed since the
    chat's latest turn began, marked by their state; ``answering`` the
    requests this chat took up that wait on other chats — ``[{request,
    closing, open}]``: the answers and notices that have arrived for it (a
    send carrying the request takes them) and its sub-requests still open.
    ``relayed_context`` is true while the chat's history or summary holds
    another chat's words — a landed turn that carried mail and wasn't taken
    back (``mail.relayed_context``) — so its replies keep file changes as
    proposals for the owner to apply; a tool row kept as one carries
    ``proposal`` (``_tool_proposals``), null on every other tool row, and
    one answered as proposed already ``proposal_duplicate: true`` (false on
    every other).
    """
    # The hub is read BEFORE the rows: a generation that finishes between
    # the two must show as finished with its writes visible, never as
    # "not generating" beside a row read from before its commit (a poll that
    # trusts `generating: false` would otherwise miss a fresh summary).
    generation = hub.get(conversation_id)
    in_flight = generation is not None and not generation.done
    # A running send's turn is the stream's until it lands: its rows but the
    # first stay out of the messages, the meter and the plan alike. Keyed on
    # the turn the same snapshot names — a send still queued before its
    # user row commits has none, and hides nothing.
    running = generation.turn_id if generation is not None and in_flight else None
    conversation = await usable_conversation(conversation_id, identity, db)
    cursor = await db.execute(
        "SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at, rowid",
        (conversation_id,),
    )
    message_rows = _in_flight_rows(await cursor.fetchall(), running)
    linked = await _conversation_attachments(db, conversation_id, latest=True)
    changes = await _tool_changes(db, identity.uid, conversation["project_id"], message_rows)
    proposals = await _tool_proposals(
        db, identity.uid, conversation["project_id"], message_rows
    )
    carried = await mail.carried_by(db, conversation_id)
    sent = await _sent_by_call(db, conversation_id)
    answers = await mail.answers_by_turn(db, conversation_id)
    left_waiting = await mail.left_waiting_by_turn(db, conversation_id)
    cursor = await db.execute(
        "SELECT * FROM model_settings WHERE endpoint_id = ? AND model = ?",
        (conversation["endpoint_id"], conversation["model"]),
    )
    settings_row = await cursor.fetchone()
    usage = await _usage_on(db, conversation["endpoint_id"])
    out = _conversation_out(conversation)
    out["messages"] = [
        _message_out(
            row,
            linked.get(row["id"], ()),
            changes.get(row["id"]),
            carried=carried.get(row["id"], ()),
            sent=sent.get((row["turn_id"], row["tool_call_id"])),
            answers=answers.get(row["id"], ()),
            left_waiting=left_waiting.get(row["id"], ()),
            proposal=proposals.get(row["id"]),
        )
        for row in message_rows
    ]
    held = hub.get(conversation_id)
    out["relayed_context"] = await mail.relayed_context(
        db,
        conversation_id,
        excluding=held.turn_id if held is not None and not held.done else None,
    )
    out["forked_from"] = await _forked_from(db, identity.uid, conversation)
    out["waiting_mail"] = [mail.wire(piece) for piece in await mail.waiting(db, conversation_id)]
    # A request dismissed here stays in view, marked, until the next message.
    latest = turns.last_turn(message_rows)
    shown_since = latest[0]["created_at"] if latest else ""
    inbox = await mail.requests_waiting(db, conversation_id, dismissed_since=shown_since)
    out["inbox"] = [mail.wire(piece) for piece in inbox]
    out["answering"] = [answering_out(entry) for entry in await mail.answering(db, conversation_id)]
    out["vision"] = bool(settings_row["vision"]) if settings_row is not None else False
    out["picture_tokens"] = attachments.picture_cost(settings_row)
    out["system_prompt"] = conversation["system_prompt"]
    out["draft"] = conversation["draft"]
    out["draft_max_chars"] = DRAFT_MAX_CHARS
    prefs = _parse_prefs(conversation["composer_prefs"])
    out["composer_prefs"] = prefs
    if settings_row is not None:
        config = reasoning.config_from_row(settings_row)
        level, stale = reasoning.effective_level(
            config, prefs.get("reasoning_level") if prefs is not None else None
        )
        out["reasoning"] = config.wire()
        out["reasoning_level"] = level
        out["reasoning_level_stale"] = stale
    else:
        out["reasoning"] = None
        out["reasoning_level"] = None
        out["reasoning_level_stale"] = False
    summary = _active_summary(conversation, message_rows)
    out["summary"] = (
        {
            "text": summary[0],
            "upto_message_id": summary[1],
            "created_at": conversation["summary_created_at"],
        }
        if summary is not None
        else None
    )
    out["context"] = (
        await _context_out(
            db,
            conversation,
            settings_row,
            message_rows,
            summary,
            request.app.state.settings.data_dir,
            usage=usage,
            omit_turn=running,
        )
        if settings_row is not None
        else None
    )
    # What Compact would do — the menu's state and the confirmation's
    # wording come from here, never from a client-side mirror of the rule.
    if settings_row is not None:
        chosen, _, _ = await _compaction_plan(
            db,
            conversation,
            settings_row,
            message_rows,
            summary,
            request.app.state.settings.data_dir,
            usage=usage,
            omit_turn=running,
        )
        out["compact"] = chosen.wire()
    else:
        out["compact"] = None
    offered = (
        tools.offered(conversation, settings_row, usage=usage)
        if settings_row is not None
        else None
    )
    out["tools"] = offered
    out["tools_changed"] = _tools_changed(message_rows, offered)
    out["project"] = None
    if conversation["project_id"] is not None:
        cursor = await db.execute(
            "SELECT name FROM projects WHERE id = ?", (conversation["project_id"],)
        )
        project_row = await cursor.fetchone()
        out["project"] = {
            "id": conversation["project_id"],
            "name": project_row["name"] if project_row is not None else "",
            "number": conversation["project_number"],
            "encrypted": codec.is_encrypted(conversation["project_id"]),
        }
    out["generating"] = in_flight
    out["generating_kind"] = None
    out["generating_for"] = None
    out["generation_id"] = None
    out["sending"] = hub.user_preflight(conversation_id)
    if generation is not None and in_flight:
        automatic = generation.origin == AUTO
        out["generating_kind"] = "automatic" if automatic else generation.kind
        out["generation_id"] = generation.id
        out["generating_since"] = generation.started_at.isoformat()
        if automatic:
            out["generating_for"] = _holder_for(generation)
    scheduler = getattr(request.app.state, "scheduler", None)
    waiting = scheduler.waiting if scheduler is not None else {}
    out["automatic"] = (
        {"queued": True, "cause": waiting[conversation_id]}
        if conversation_id in waiting
        else None
    )
    return out


async def _sent_by_call(
    db: aiosqlite.Connection, conversation_id: str
) -> dict[tuple[str | None, str | None], mail.Piece]:
    """What the chat's send_message calls stored, by the call's turn and id
    — how a tool row names its call."""
    return {
        (piece.sender_turn_id, piece.call_id): piece
        for piece in (await mail.sent_from(db, conversation_id)).values()
    }


async def _forked_from(
    db: aiosqlite.Connection, uid: str, conversation: Mapping[str, Any]
) -> dict[str, Any] | None:
    """A fork's source as it was copied — ``{id, number, title, at}`` from
    the snapshots, ``id`` null once that chat is deleted — else null."""
    source_id = _row_field(conversation, "forked_from")
    if source_id is None:
        return None
    async with db.execute(
        "SELECT 1 FROM conversations WHERE id = ? AND user_uid = ?", (source_id, uid)
    ) as cursor:
        alive = await cursor.fetchone() is not None
    return {
        "id": source_id if alive else None,
        "number": conversation["forked_from_number"],
        "title": conversation["forked_from_title"],
        "at": conversation["forked_at"],
    }


async def _tool_changes(
    db: aiosqlite.Connection,
    uid: str,
    project_id: str | None,
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Each write tool row's ``change`` among ``rows`` (the detail's shape,
    ``get_conversation``), joined from the version whose plain
    ``message_id`` is the row: the owner's versions only. A deleted file's
    path is the one its call named."""
    # A fork's copied row shows its source's version (display only).
    lookup = {
        _row_field(row, "copied_from") or row["id"]: row["id"]
        for row in rows
        if row["role"] == "tool" and _row_field(row, "tool_name") in tools.WRITE_TOOL_NAMES
    }
    ids = list(lookup)
    found: list[aiosqlite.Row] = []
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        cursor = await db.execute(
            "SELECT v.message_id, v.id, v.entry_id, v.number, v.parent_version_id,"
            " v.turn_base_version_id, v.action, v.hidden_at, v.undone_at,"
            " (SELECT MAX(w.number) FROM project_file_versions w WHERE w.entry_id = v.entry_id"
            "   AND w.hidden_at IS NULL) AS latest_number"
            " FROM project_file_versions v WHERE v.owner_uid = ?"
            f" AND v.message_id IN ({','.join('?' * len(chunk))})",
            (uid, *chunk),
        )
        found.extend(await cursor.fetchall())
    if not found:
        return {}
    paths: dict[str, str] = {}
    if project_id is not None:
        tree = await filestore.project_tree(db, project_id, uid)
        paths = {entry.id: entry.path for entry in tree}
    named = _call_paths(rows)
    out: dict[str, dict[str, Any]] = {}
    for row in found:
        gone = row["entry_id"] not in paths
        row_id = lookup[row["message_id"]]
        out[row_id] = {
            "file_id": row["entry_id"],
            "path": paths.get(row["entry_id"]) or named.get(row_id, ""),
            "version_id": row["id"],
            "number": row["number"],
            "parent_version_id": row["parent_version_id"],
            "turn_base_version_id": row["turn_base_version_id"],
            "action": row["action"],
            "latest_number": None if gone else row["latest_number"],
            "gone": gone,
            "version_gone": gone or row["hidden_at"] is not None,
            "undone": row["undone_at"] is not None,
            # Only on a fork's copy: every other path builds this shape too.
            **({"copied": True} if row_id != row["message_id"] else {}),
        }
    return out


async def _tool_proposals(
    db: aiosqlite.Connection,
    uid: str,
    project_id: str | None,
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Each write tool row's ``proposal`` among ``rows`` — a write kept as
    a proposal (``tools.relayed_result``) — as ``{id, path, action,
    file_id, reason, new_file, applied}``: ``id`` the row's, ``path`` as its
    call named it (the store's spelling), ``action`` ``write`` | ``edit`` |
    ``append``, ``file_id`` the file applying it would change now (null:
    none; once applied, the file it changed), ``reason`` ``carried`` (the
    reply carried another chat's words) | ``context`` (the chat held them),
    ``new_file`` no file was at its path when it was proposed, and
    ``applied`` the version it made, ``{version_id, number}``, else null.
    The owner's only."""
    names = {
        row["id"]: _row_field(row, "tool_name")
        for row in rows
        if row["role"] == "tool" and _row_field(row, "tool_name") in tools.WRITE_TOOL_NAMES
    }
    ids = list(names)
    copied = {row["id"] for row in rows if _row_field(row, "copied_from")}
    found: list[aiosqlite.Row] = []
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        cursor = await db.execute(
            "SELECT p.message_id, p.path, p.reason, p.file_id AS proposed_file_id,"
            " p.applied_version_id, p.applied_number, v.entry_id"
            " FROM file_proposals p LEFT JOIN project_file_versions v"
            " ON v.id = p.applied_version_id AND v.owner_uid = p.owner_uid"
            f" WHERE p.owner_uid = ? AND p.message_id IN ({','.join('?' * len(chunk))})",
            (uid, *chunk),
        )
        found.extend(await cursor.fetchall())
    files: dict[str, str | None] = {}
    out: dict[str, dict[str, Any]] = {}
    for row in found:
        file_id = row["entry_id"]
        if file_id is None:
            if row["path"] not in files:
                files[row["path"]] = await turnrun.proposal_file(db, project_id, uid, row["path"])
            file_id = files[row["path"]]
        applied = row["applied_version_id"]
        out[row["message_id"]] = {
            "id": row["message_id"],
            "path": row["path"],
            "action": tools.PROPOSAL_ACTIONS[names[row["message_id"]]],
            "file_id": file_id,
            "reason": row["reason"],
            "new_file": row["proposed_file_id"] is None,
            "applied": (
                {"version_id": applied, "number": row["applied_number"]} if applied else None
            ),
            **({"copied": True} if row["message_id"] in copied else {}),
        }
    return out


async def _latest_changes(
    db: aiosqlite.Connection, uid: str, project_id: str | None, rows: list[dict[str, Any]]
) -> None:
    """The buffered body's tool rows with each ``change`` as the detail gives
    it now: a step's row was built when it committed, and a later step's
    write of the same file has moved the file's latest since."""
    if not any(row.get("change") for row in rows):
        return
    try:
        fresh = await _tool_changes(db, uid, project_id, rows)
    except Exception as exc:  # noqa: BLE001 — the reply stands; a refetch corrects it
        logger.warning("buffered changes not refreshed: %s", type(exc).__name__)
        return
    for row in rows:
        change = fresh.get(row["id"])
        if change is not None and row.get("change"):
            row["change"] = {**change, "path": change["path"] or row["change"]["path"]}


def answering_out(entry: mail.Answering) -> dict[str, Any]:
    """A request a chat is answering that waits on other chats, on the
    wire: ``{request, closing, open}``."""
    return {
        "request": mail.wire(entry.request),
        "closing": [mail.wire(piece) for piece in entry.closing],
        "open": [mail.wire(piece) for piece in entry.open],
    }


async def _latest_mail(
    db: aiosqlite.Connection,
    conversation_id: str,
    user_message: dict[str, Any],
    rows: list[dict[str, Any]],
) -> None:
    """The buffered body's mail as it stands now the turn has landed: what
    the start row carried is read, what the steps sent waits, the answers
    it gave have gone, and what it left waiting on other chats."""
    try:
        turn_id = user_message["id"]
        user_message["mail"] = await _carried_wire(db, conversation_id, turn_id)
        answers = (await mail.answers_by_turn(db, conversation_id)).get(turn_id, [])
        left = (await mail.left_waiting_by_turn(db, conversation_id)).get(turn_id, [])
        user_message["answers"] = [mail.wire(piece) for piece in answers]
        user_message["left_waiting"] = [mail.wire(piece) for piece in left]
        pieces = await _mail_pieces(db, [row["sent"]["id"] for row in rows if row.get("sent")])
    except Exception as exc:  # noqa: BLE001 — the reply stands; a refetch corrects it
        logger.warning("buffered mail not refreshed: %s", type(exc).__name__)
        return
    for row in rows:
        sent = row.get("sent")
        if sent and sent["id"] in pieces:
            row["sent"] = mail.wire(pieces[sent["id"]])


def _call_paths(rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Each tool row's path as its call named it, cleaned."""
    by_call: dict[tuple[Any, Any], str] = {}
    for row in rows:
        for call in _stored_calls(_row_field(row, "tool_calls")) or []:
            try:
                parsed = json.loads(call.get("arguments") or "")
            except (ValueError, RecursionError):
                continue
            if isinstance(parsed, dict) and isinstance(parsed.get("path"), str):
                key = (_row_field(row, "turn_id"), call.get("id"))
                by_call[key] = upstream.clean_model_text(parsed["path"], tools.SUMMARY_MAX_CHARS)
    return {
        row["id"]: by_call[key]
        for row in rows
        if row["role"] == "tool"
        and (key := (_row_field(row, "turn_id"), _row_field(row, "tool_call_id"))) in by_call
    }


def _refused_after_sweep(exc: HTTPException, earlier: dict[str, Any]) -> JSONResponse:
    """A refusal after a pre-flight sweep took an earlier reply back: the
    usual body, with the sweep's notice in ``notices`` beside its
    ``detail`` — that reply's file changes are never undone unsaid."""
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "notices": [earlier]},
        headers=exc.headers,
    )


def _tools_changed(
    message_rows: Sequence[Mapping[str, Any]], offered: Sequence[Mapping[str, Any]] | None
) -> str | None:
    """How the tools list the next request carries differs from the one the
    latest reply's request carried (its stamp): ``gained``, ``lost``,
    ``messaging`` (the message tools are all that is new), ``changed``, or
    None — no reply, or the same list."""
    latest = next((row for row in reversed(message_rows) if row["role"] == "assistant"), None)
    if latest is None:
        return None
    stamp, now = _row_field(latest, "tools_hash"), tools.tools_hash(offered)
    if stamp == now:
        return None
    if stamp is None:
        return "gained"
    if now is None:
        return "lost"
    before = tools.without_messaging(offered)
    if len(before) < len(offered or ()) and stamp == tools.tools_hash(before):
        return "messaging"
    return "changed"


@router.get("/conversations/{conversation_id}/meta")
async def conversation_meta(
    conversation_id: str,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """One conversation in the list shape — Simple or in a project — for a
    client that meets an id in neither list it holds (a deep link to a
    project chat, or a chat created on another device)."""
    return _conversation_out(await usable_conversation(conversation_id, identity, db))


@router.put("/conversations/{conversation_id}")
async def rename_conversation(
    conversation_id: str,
    body: ConversationRename,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Rename (title only; 422 on empty/whitespace title). A renamed title
    counts as typed: the first send and Undo leave it alone. Returns the
    updated conversation as in ``list_conversations``."""
    conversation = await usable_conversation(conversation_id, identity, db)
    title = body.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="title must not be empty")
    now = _now()
    await db.execute(
        "UPDATE conversations SET title = ?, title_origin = 'user', updated_at = ?"
        " WHERE id = ?",
        (codec.seal(conversation["project_id"], title), now, conversation_id),
    )
    await db.commit()
    out = _conversation_out(conversation)
    out["title"] = title
    out["updated_at"] = now
    return out


@router.put("/conversations/{conversation_id}/draft")
async def save_draft(
    conversation_id: str,
    body: DraftUpdate,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Server-synced composer draft (owner only, 404 otherwise): a message
    started on one device is finishable on another. Body ``{draft: str|null,
    composer_prefs?: {reasoning_level?, streaming}}`` (a stored
    ``long_response`` from before M5.2 is tolerated and ignored); null
    and "" both clear the draft. ``composer_prefs`` (M1.5, reshaped M3.5) is
    the per-conversation composer memory riding the same debounced autosave
    — the two toggles as strict booleans, an optional nullable
    ``reasoning_level`` id (absent or null = the row's default; not checked
    against the row here — the detail resolves a stale one), nothing else
    (422 otherwise); omitted or null leaves the stored prefs untouched, so a
    draft-only save never wipes them. ``seen`` (the client's last-saved
    draft, "" for none): 409 ``{error: "draft_changed", draft}`` and nothing
    written, prefs included, when the stored draft is neither it nor the new
    one; without it the draft is written whatever is stored. Debounce is the
    CLIENT's job — every keystroke must not become a request. Returns
    ``{"draft", "composer_prefs"}`` as stored."""
    conversation = await usable_conversation(conversation_id, identity, db)
    draft = body.draft or None
    prefs: dict[str, Any] | None = (
        _parse_prefs(conversation["composer_prefs"])
        if body.composer_prefs is None
        else body.composer_prefs.model_dump()
    )
    assignments = "draft = ?"
    values: list[Any] = [codec.seal(conversation["project_id"], draft)]
    if body.composer_prefs is not None:
        assignments += ", composer_prefs = ?"
        values.append(json.dumps(prefs))
    if body.seen is None:
        await db.execute(
            f"UPDATE conversations SET {assignments} WHERE id = ?", (*values, conversation_id)
        )
        await db.commit()
        return {"draft": draft, "composer_prefs": prefs}
    # Compared opened, written on the stored value: a sealed one differs each
    # time it is sealed, so only the raw value says that nothing came between.
    row = conversation
    for _ in range(2):
        stored = row["draft"] or None
        if stored not in (body.seen or None, draft):
            break
        cursor = await db.execute(
            f"UPDATE conversations SET {assignments} WHERE id = ? AND draft IS ?",
            (*values, conversation_id, codec.raw(row, "draft")),
        )
        await db.commit()
        if cursor.rowcount == 1:
            return {"draft": draft, "composer_prefs": prefs}
        row = await usable_conversation(conversation_id, identity, db)
    raise HTTPException(
        status_code=409, detail={"error": "draft_changed", "draft": row["draft"] or None}
    )


@router.get("/conversations/{conversation_id}/draft")
async def read_draft(
    conversation_id: str, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """``{"draft", "latest"}``, the draft as stored and the last message's id
    (null for none): what a page coming back to a chat asks, to take up what
    another device did meanwhile (404 and refusals as the detail's)."""
    conversation = await usable_conversation(conversation_id, identity, db)
    cursor = await db.execute(
        "SELECT id FROM messages WHERE conversation_id = ?"
        " ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (conversation_id,),
    )
    last = await cursor.fetchone()
    return {"draft": conversation["draft"] or None, "latest": last["id"] if last else None}


@router.delete("/conversations/{conversation_id}", status_code=204)
async def delete_conversation(
    conversation_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> None:
    """Delete a conversation; its messages go with it (FK cascade), and so do
    their attachments — rows and files (M2, see the ordering note below).

    Any in-flight generation is wound down FIRST — a hub
    cancel, so its rollback (which writes to the very rows this route
    deletes) runs against a still-present row and subscribers get the
    ``cancelled`` terminal; an outcome already settling is waited out and
    lands normally before the row goes. Pre-fix, the delete severed the
    hub's only cancel path (it sat behind this row) and the task died on an
    FK violation — a 500 on the open send. The wait is bounded
    (``WIND_DOWN_TIMEOUT_S``), so a wedged task cannot make a conversation
    undeletable; on timeout the delete proceeds and the leftover task's
    writes fall into its own failure handling. The wind-down covers
    generations REGISTERED when it runs: one that registers after it (a
    concurrent send still inside its pre-flight availability probe) is
    classified by the generation task itself — ``conversation_gone``, not a
    500 (see ``send_message``).

    Automatic replies first: the scheduler closes the chat (nothing
    automatic starts in it), and an automatic pre-flight here stops.

    Then, under ``BEGIN IMMEDIATE`` taken after the wind-down,
    ``deletion.delete_chat_rows`` (an unfinished turn's file changes taken
    back, collect, delete conversation, delete rows, release, and bump a
    project chat's project: deleting a chat is activity for it), the commit,
    and only then the files unlinked (``deletion.unlink_deleted``; the order
    and why: ``bungalow.deletion``). The lock holds from the look for an
    unfinished turn to the delete, so a leftover step whose wind-down timed
    out can't commit in between. The ids are collected after the wind-down,
    whose rollback may unlink some — those stay for the janitor, as any
    rolled-back upload does. After the commit, an automatic answer another
    chat is writing to a request the delete withdrew is cancelled by its id
    (``scheduler.cancel_answering``), the owner's activity feed hears the
    chat went and re-reads its project (its questions withdrawn, its askers
    told), and the scheduler forgets the chat.
    """
    conversation = await usable_conversation(conversation_id, identity, db, keyless=True)
    project_id = conversation["project_id"]
    scheduler = request.app.state.scheduler
    # Nothing automatic starts here from now; an automatic pre-flight stops
    # (putting nothing back: the delete closes what it would carry). A
    # person's send still in its pre-flight finds the chat gone at its insert.
    scheduler.close(conversation_id)
    try:
        hub.stop_preflights(conversation_id, automatic_only=True, reason="delete")
        await hub.wind_down(conversation_id)
        await db.execute("BEGIN IMMEDIATE")
        try:
            deleted = await deletion.delete_chat_rows(db, identity.uid, [conversation_id])
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        # The answers other chats were writing automatically to its questions.
        scheduler_module.cancel_answering(deleted.withdrawn)
        feed.chats_gone(identity.uid, [conversation_id], project_id)
        if project_id is not None:
            feed.refresh_project(identity.uid, project_id)
        await asyncio.to_thread(
            deletion.unlink_deleted, request.app.state.settings.data_dir, deleted
        )
    finally:
        scheduler.forget(conversation_id)


@router.get("/conversations/{conversation_id}/mail-summary")
async def conversation_mail_summary(
    conversation_id: str,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, list[dict[str, Any]]]:
    """What deleting the chat would do to the mail between chats, for the
    delete confirm (``mail.delete_summary``, read ahead of
    ``mail.withdraw_deleted_chats``): ``{unsent, asked, questions,
    waiting}``, each a list of pieces in the wire shape — ``unsent``, the
    notes and requests it sent that nothing carried yet (they won't
    arrive); ``asked``, its requests other chats are answering (withdrawn);
    ``questions``, requests to it, waiting or being answered (withdrawn,
    their askers told); ``waiting``, the notes, answers and notices waiting
    for it (they go with it). All empty for a chat with no live mail, a
    Simple chat included. Owner-scoped, and refused for a project chat
    while Project Mode is off. Reads only."""
    await usable_conversation(conversation_id, identity, db)
    summary = await mail.delete_summary(db, identity.uid, conversation_id)
    return {
        "unsent": [mail.wire(piece) for piece in summary.unsent],
        "asked": [mail.wire(piece) for piece in summary.asked],
        "questions": [mail.wire(piece) for piece in summary.questions],
        "waiting": [mail.wire(piece) for piece in summary.waiting],
    }


@router.get("/conversations/{conversation_id}/availability")
async def conversation_availability(
    conversation_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Observed availability of the pinned model — checked now, never cached.

    Response: ``{"available": true | false | null, "reason"}`` — tri-state
    since M4 (``bungalow.availability``): false with a DEFINITIVE reason —
    ``model_disabled`` (settings row missing or not enabled — distinct
    banner: "disabled by an admin"), ``endpoint_unreachable`` (never
    connected, or a 503 / 4xx listing), ``model_not_listed`` (endpoint up,
    model absent from /v1/models); null with an INCONCLUSIVE one —
    ``probe_timeout`` (reached, no listing within the probe bound),
    ``upstream_timeout`` (504), ``upstream_error`` (502) — on which the
    client keeps its last state; true with ``reason`` None.
    """
    conversation = await usable_conversation(conversation_id, identity, db)
    # One definition of the body: the shape lives on the NamedTuple the send
    # gate and the picker read too, so a route cannot drift from it.
    return (await check_availability(request.app, db, conversation)).wire()


@router.get("/conversations/{conversation_id}/stream")
async def reattach_stream(
    conversation_id: str,
    identity: CurrentUser,
    db: DbConnection,
    after: Annotated[str | None, Query(max_length=128)] = None,
) -> StreamingResponse:
    """Reattach to the in-flight generation (owner only): SSE replaying every
    buffered event from the start, then following live until ``done``/``error``
    — the cross-device half of the generating indicator, for streaming AND
    non-streaming sends alike (the latter simply yields its terminal event).
    ``after``: the id of the last frame the client applied; when it names this
    generation the replay resumes after it (a dropped connection's view goes on
    without being rebuilt), else it starts over — the first frame's id says
    which.

    404 JSON when nothing is generating — the client treats that as "already
    done" and refetches the conversation. Closing this response never affects
    the generation; stopping one is the explicit ``POST …/cancel``.
    """
    conversation = await usable_conversation(conversation_id, identity, db)
    unlocked = _stream_guard(conversation["project_id"])
    generation = hub.get(conversation_id)
    if generation is None:
        raise HTTPException(status_code=404, detail="no active generation")
    return StreamingResponse(
        _sse_frames(generation, resume_start(generation, after), unlocked),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.get("/conversations/{conversation_id}/messages/{message_id}")
async def get_tool_result(
    conversation_id: str,
    message_id: str,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """A tool row's whole result, which the detail serves clipped to
    ``tools.TOOL_PREVIEW_CHARS`` (with ``content_chars``): ``{id, content}``
    — or a step row's calls whole, whose write arguments the detail clips:
    ``{id, tool_calls}``. Owner-scoped like every conversation route, and
    refused for a project chat while Project Mode is off; 404 ``message not
    found`` for a row of another conversation or any row that is neither."""
    await usable_conversation(conversation_id, identity, db)
    cursor = await db.execute(
        "SELECT id, role, content, tool_calls FROM messages WHERE id = ? AND conversation_id = ?"
        " AND (role = 'tool' OR (role = 'assistant' AND tool_calls IS NOT NULL))",
        (message_id, conversation_id),
    )
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="message not found")
    if row["role"] == "tool":
        return {"id": row["id"], "content": row["content"]}
    return {"id": row["id"], "tool_calls": _stored_calls(row["tool_calls"])}


@router.get("/conversations/{conversation_id}/sends/{send_id}")
async def send_state(
    conversation_id: str, send_id: str, identity: CurrentUser, db: DbConnection
) -> dict[str, str]:
    """What became of a send whose answer never arrived, by the id its page
    gave it: ``{state}`` — ``running``, ``landed``, ``back`` (nothing of it is
    in the chat) or ``unknown`` (a restart since, or too long ago)."""
    await usable_conversation(conversation_id, identity, db, keyless=True)
    return {"state": hub.send_state(conversation_id, send_id) or "unknown"}


class CancelIn(BaseModel):
    """``generation_id``: the generation the Stop means (as the activity
    feed names it); ``send_id``: the send or Compact it means, by the id the
    client gave it, while no generation id is known. Optional, and the body
    with them."""

    model_config = ConfigDict(extra="forbid")

    generation_id: StrictStr | None = Field(default=None, max_length=64)
    send_id: StrictStr | None = Field(default=None, max_length=64)


@router.post("/conversations/{conversation_id}/cancel")
async def cancel_generation(
    conversation_id: str,
    identity: CurrentUser,
    db: DbConnection,
    body: CancelIn | None = None,
) -> dict[str, Any]:
    """Cancel the in-flight generation (owner only, 404 otherwise — a foreign
    live generation is as invisible as its conversation).

    200 ``{"cancelled": true}`` when THIS call aborted it: the task is
    cancelled, the partial discarded, the user message rolled back to
    ``conversations.draft``, and every subscriber gets the distinct
    ``cancelled`` terminal event (not an ``error``) carrying ``{draft}``.
    The DB work happens in the cancelled task, after this response — the
    ``cancelled`` event, appended post-rollback, is the settlement signal.
    Also 200 when no generation is registered yet but a send or compaction
    for this conversation is still in its pre-flight: that route answers
    cancelled instead of starting (a send: the ``cancelled`` event, or the
    buffered ``{cancelled, draft}``; a compaction: ``{cancelled: true}``).

    409 ``{"error": "nothing_to_cancel"}`` when there is nothing to abort:
    no generation in flight, already finished, the outcome already settling —
    persistence begun (cancel-after-persist is a no-op by contract — the
    final answer that has begun landing is never torn back out; a tool
    turn's earlier steps, committed as they ran, go with a Stop) or a
    failure's rollback in progress (the ``error`` event still arrives) — or
    a previous cancel already in flight.

    With ``generation_id`` the Stop names the generation it means: 409
    ``{"error": "stale"}`` when another holds the conversation, and
    ``nothing_to_cancel`` when that one is no longer running — a pre-flight
    is never stopped then, since it is not the one named. Without it, as
    above — except that an automatic reply is never stopped unnamed: a Stop
    that names nothing (a person's own reply, as the page last saw it) is
    409 ``{"error": "stale", "generation_id", "for"}`` while one holds the
    conversation, which it leaves alone. The generation records ``stop`` as
    its cancel reason, and so does a stopped pre-flight (an automatic one,
    which has no id to name, gives up its question).

    With ``send_id`` (and no ``generation_id``) the Stop means that send or
    Compact only: the generation started from it, else its pre-flight, else
    409 ``nothing_to_cancel`` — another device's is never stopped. With
    neither id (an older client), a pre-flight is stopped only while at
    most one of the person's own is open here; with two (two devices
    sending), 409 ``{"error": "stale"}`` and nothing is stopped.
    """
    await usable_conversation(conversation_id, identity, db, keyless=True)
    generation_id = body.generation_id if body is not None else None
    send_id = body.send_id if body is not None else None
    held = hub.get(conversation_id)
    if generation_id is None and send_id is not None:
        if held is not None and not held.done and held.send_id == send_id:
            if not hub.cancel(conversation_id, reason="stop", generation_id=held.id):
                raise HTTPException(status_code=409, detail={"error": "nothing_to_cancel"})
        elif not hub.stop_preflights(conversation_id, reason="stop", send_id=send_id):
            raise HTTPException(status_code=409, detail={"error": "nothing_to_cancel"})
        return {"cancelled": True}
    if generation_id is None and held is not None and not held.done and held.origin == AUTO:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "stale",
                "generation_id": held.id,
                "for": _holder_for(held),
            },
        )
    try:
        cancelled = hub.cancel(conversation_id, reason="stop", generation_id=generation_id)
    except Stale:
        raise HTTPException(status_code=409, detail={"error": "stale"}) from None
    # Pre-flights are consulted only when no generation holds the slot: a
    # settling or already-cancelled one is refused, never redirected at
    # another device's send.
    if (
        not cancelled
        and generation_id is None
        and not _in_flight(conversation_id)
        and hub.user_preflights(conversation_id) > 1
    ):
        raise HTTPException(status_code=409, detail={"error": "stale"})
    if not cancelled and (
        generation_id is not None
        or _in_flight(conversation_id)
        or not hub.stop_preflights(conversation_id, reason="stop")
    ):
        raise HTTPException(status_code=409, detail={"error": "nothing_to_cancel"})
    return {"cancelled": True}


class UndoIn(BaseModel):
    """What the client believes the latest exchange is. When given, the
    route refuses (409 ``stale``) if the conversation has moved on — another
    device's send, a refetch that failed — so the dialog the reader confirmed
    always describes what is removed; ``files`` is the digest of
    ``GET …/file-changes`` the dialog was worded from (409 ``files_changed``
    when what the revert would do has changed since), ``mail`` its
    ``mail_digest`` likewise (409 ``mail_changed``). Headless callers may
    omit all four."""

    user_id: str | None = None
    reply_id: str | None = None
    files: str | None = Field(default=None, max_length=64)
    mail: str | None = Field(default=None, max_length=64)


def _undo_mail(turn_mail: mail.TurnMail) -> tuple[dict[str, list[dict[str, Any]]], str]:
    """What taking a turn back would do to its mail, for Undo's question:
    ``withdrawn`` — sent and still waiting, it never arrives (an answer
    among them: its request waits to be answered again), or a request
    another chat has taken up, taken back; ``kept`` — sent and already
    carried, read or answered, it stays (an answer: its request stays
    answered); ``returned`` — carried by the turn, it waits again: a request
    for the user, a closing piece (``closing_for``: ``{id, number, from}``
    of the question it goes back to wait for, riding only a message for
    that question) or else for the next message (save what a chat since
    deleted sent, which is withdrawn instead, and a reminder, never put
    back); ``answered`` — the requests the turn answered, as they stand;
    ``replies`` — answers and notices waiting here about requests the turn
    sent, withdrawn with it. And the digest Undo sends back (the first 16
    hex of the sha256 of the sorted ``group:id``, then each
    ``closing:id:request``)."""

    def taken_back(piece: mail.Piece) -> bool:
        return piece.state in (mail.PENDING, mail.QUEUED) or (
            piece.kind == mail.REQUEST and piece.state in (mail.DELIVERED, mail.READ)
        )

    groups = {
        "withdrawn": [p for p in turn_mail.sent if taken_back(p)],
        "kept": [
            p
            for p in turn_mail.sent
            if p.state in (mail.DELIVERED, mail.READ, mail.ANSWERED) and not taken_back(p)
        ],
        "returned": [
            p for p in turn_mail.carried if not mail.sender_gone(p) and not p.reminder
        ],
        "answered": list(turn_mail.answered),
        "replies": list(turn_mail.replies),
    }
    items = sorted(f"{group}:{piece.id}" for group, pieces in groups.items() for piece in pieces)
    items += sorted(f"closing:{key}:{piece.id}" for key, piece in turn_mail.closing_for.items())
    digest = hashlib.sha256("\n".join(items).encode()).hexdigest()[:16]
    wired = {group: [mail.wire(piece) for piece in pieces] for group, pieces in groups.items()}
    for out in wired["returned"]:
        waiting_for = turn_mail.closing_for.get(out["id"])
        if waiting_for is not None:
            out["closing_for"] = {
                "id": waiting_for.id,
                "number": waiting_for.number,
                "from": mail.wire(waiting_for)["from"],
            }
    return wired, digest


@router.get("/conversations/{conversation_id}/file-changes")
async def file_changes(
    conversation_id: str,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """What taking a turn back would do to each file it changed — the
    running turn's while a send is generating, else the last turn's:
    ``{turn_id, running, files: [{file_id, path, created, outcome, why?,
    by?, to_number?}], digest, mail: {withdrawn, kept, returned, answered,
    replies}, mail_digest}`` (``filestore.turn_changes``: ``outcome``
    ``undo`` | ``to_later`` | ``remove`` | ``keep`` | ``lost``; ``by``
    ``{kind: "you"}`` or ``{kind: "chat", conversation_id, title}``), by
    path. ``digest`` (``filestore.changes_digest``) is what Undo sends back
    as ``files``. ``mail`` is what it would do to the turn's mail
    (``_undo_mail``: pieces in the wire shape), ``mail_digest`` what Undo
    sends back as ``mail``. ``files`` and ``mail``'s lists are empty when
    the turn has none, and ``turn_id`` null when there is no turn.
    Owner-scoped, and refused for a project chat while Project Mode is off.
    Reads only."""
    await usable_conversation(conversation_id, identity, db)
    generation = hub.get(conversation_id)
    running = (
        generation.turn_id
        if generation is not None and not generation.done and generation.kind == "send"
        else None
    )
    turn_id = running
    if turn_id is None:
        cursor = await db.execute(
            "SELECT id, role, turn_id, copied_from FROM messages WHERE conversation_id = ?"
            " ORDER BY created_at, rowid",
            (conversation_id,),
        )
        last = turns.last_turn(await cursor.fetchall())
        if last and last[0]["copied_from"] is not None:
            raise HTTPException(status_code=409, detail={"error": "copied"})
        turn_id = last[0]["id"] if last else None
    changes = await filestore.turn_changes(db, identity.uid, turn_id) if turn_id else []
    sent_and_carried = (
        await mail.turn_mail(db, conversation_id, turn_id) if turn_id else mail.TurnMail([], [])
    )
    undone_mail, mail_digest = _undo_mail(sent_and_carried)
    return {
        "turn_id": turn_id,
        "running": running is not None,
        "files": [change.out() for change in changes],
        "digest": filestore.changes_digest(changes),
        "mail": undone_mail,
        "mail_digest": mail_digest,
    }


@router.post("/conversations/{conversation_id}/undo")
async def undo_last_exchange(
    conversation_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
    body: UndoIn | None = None,
) -> dict[str, Any]:
    """M8.2: take the latest turn back — the last row that starts a turn (the
    user's message) and every row after it: its reply, and a tool turn's
    steps and results — and return the message to the composer as the
    server-synced draft, exactly as a cancelled send does
    (``turns.return_to_draft``: the attachments are unlinked, never deleted,
    and re-link on the next send; the draft merges with a newer one).
    200 ``{draft, attachment_ids, attachments}``, the ids being the returned
    uploads, for the client to show as chips — plus ``dropped: [{id,
    filename, why}]`` when some came back no more: a project file's version
    hidden or detached since the message was sent is dropped, never returned
    (``why`` ``file_deleted`` or ``version_deleted``).

    One level only, and never history editing: the turn must be the last
    thing in the conversation. 409 ``{"error": "already_generating"}`` while
    a generation or compaction holds the conversation (``automatic_busy``,
    as a send's, while an automatic reply does); 422
    ``{"error": "nothing_to_undo"}`` when no row starts a turn; 422
    ``{"error": "behind_summary"}`` when the turn is at or before the
    compaction cutoff (the ladder's lowest rung only) — removing a
    summarised message would make the summary stop applying (its seam FK
    goes NULL); 409 ``{"error": "stale"}`` when the body names a turn that
    is no longer the latest (``user_id`` its first row, ``reply_id`` its
    last, null when the turn is the user row alone); 409 ``{"error":
    "files_changed"}`` when the body's ``files`` — the digest of ``GET
    …/file-changes`` the dialog was worded from — no longer matches what
    taking the turn back would do to its files (nothing is undone; the
    conversation itself is untouched); 409 ``{"error": "mail_changed"}``
    likewise for the body's ``mail`` against the turn's mail (its
    ``mail_digest``): what the turn sent that is still waiting is withdrawn
    and what it carried waits again, and what was already read stays;
    503 ``{"error": "busy"}`` when the
    store's write lock can't be had just now. Owner-scoped like every
    conversation route (404 otherwise). Against a concurrent send: the hub's
    epoch is bumped before the rows are read, and a send that passed its own
    check before that refuses to insert (``conversation_changed``) — see
    ``send_message``. The turn's file changes are taken back with it, in the
    same ``BEGIN IMMEDIATE`` (taken right after the bump, before any read):
    ``files`` in the response says what that did (``RevertReport``: undone,
    to_later, removed, kept, lost, dropped), absent when nothing. The
    returned ``attachments`` carry the upload's shape (``token_estimate``,
    ``context_length``) so the composer's chips keep their accounting; a
    conversation left empty gets
    ``NEW_CONVERSATION_TITLE`` back so the next send titles it, unless its
    title was typed.

    An automatic turn (the last reply was one the app started) is taken
    back the same way with no draft: its file changes put back (later
    changes kept), what it carried waiting for the user again, and a
    question it answered waiting here again — if its asker already has the
    answer, it keeps it and is told it was taken back (answering again
    sends a second one); its reply is refunded to its chain. One that never
    landed (its rollback failed) was never charged and is refunded nothing:
    it is taken back with the end its rollback meant (the give-up, the
    pause) when this process knows it, else what it carried waits for the
    user. The mail the Undo withdraws that another chat is answering
    automatically stops that answer, by its generation's id. The owner's
    activity feed re-reads the project."""
    conversation = await usable_conversation(conversation_id, identity, db)
    held = hub.get(conversation_id)
    if held is not None and not held.done:
        raise _held_by(held)
    hub.bump(conversation_id)
    # The store's write lock before the rows are read: the checks, the file
    # digest, the deletes and the revert all see one state.
    try:
        await db.execute("BEGIN IMMEDIATE")
    except aiosqlite.OperationalError:
        raise HTTPException(status_code=503, detail={"error": "busy"}) from None
    try:
        returned, dropped, last, turn, row = await _undo_rows(
            db, request, identity, conversation, conversation_id, body
        )
    except BaseException:
        if db.in_transaction:
            await db.rollback()
        raise
    files = dropped.files
    back = dropped.mail
    if back:
        # An automatic answer another chat is writing to a request this turn
        # sent is stopped, by its id, now the request is withdrawn.
        scheduler_module.cancel_answering(back.withdrawn)
    request.app.state.scheduler.wake()
    # Other chats' mail and marks moved with it (withdrawn, waiting again,
    # an asker told), and a revert changed the files.
    project_id = conversation["project_id"]
    if project_id is not None:
        feed.refresh_project(identity.uid, project_id)
        if files:
            feed.files_changed(identity.uid, project_id)
    else:
        feed.refresh(identity.uid, chats=[conversation_id])
    logger.info(
        "undo conversation=%s uid=%s reply_removed=%s steps=%d attachments=%d dropped=%d"
        " files=%d mail_withdrawn=%d mail_returned=%d",
        conversation_id,
        identity.uid,
        last is not None,
        sum(1 for item in turn if item["has_calls"]),
        len(returned),
        len(dropped),
        sum(len(items) for items in files.out().values()) if files else 0,
        len(back.withdrawn) if back else 0,
        len(back.returned) if back else 0,
    )
    gone = {item["id"] for item in dropped}
    kept = [a for a in returned if a["id"] not in gone and a["source_id"] not in gone]
    out: dict[str, Any] = {
        "draft": row["draft"],
        **attachments.returned_out(kept, row["context_length"]),
    }
    if dropped:
        out["dropped"] = list(dropped)
    if files:
        out["files"] = files.out()
    return out


class RegenerateIn(BaseModel):
    """The turn the client shows as latest — both ids, the only guard
    against a retried request regenerating twice — the digests its question
    was worded from (Undo's), and a send's ``stream`` and ``send_id``."""

    user_id: StrictStr = Field(max_length=64)
    reply_id: StrictStr = Field(max_length=64)
    files: str | None = Field(default=None, max_length=64)
    mail: str | None = Field(default=None, max_length=64)
    stream: bool = False
    send_id: StrictStr | None = Field(default=None, max_length=64)


REGENERATED = "reply_regenerated"
REGENERATED_DETAIL = "The earlier reply was removed."


@dataclasses.dataclass
class _TakenBack:
    content: str
    level: str | None
    kept: list[dict[str, Any]]
    context_length: int
    candidates: list[str]
    dropped: turns.Returned
    notice: dict[str, Any]


@router.post("/conversations/{conversation_id}/regenerate", status_code=201)
async def regenerate_reply(
    conversation_id: str,
    body: RegenerateIn,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> Any:
    """M20: take the latest turn's reply back as Undo does — its file
    changes, its mail, its rows — and send the same message again: its
    text, its uploads and its reasoning level (the row's default when that
    level is offered no more), to the chat's model, tools and limits as they
    stand now, carrying again the requests it answered that wait again. The
    response is a send's; the ``reply_regenerated`` notice (``{code,
    detail, files, mail: {withdrawn, returned}}``) rides every answer and
    refusal after the take-back, as a sweep's ``earlier_reply_undone``
    does. The stored draft is never claimed by the re-send.

    Refused with nothing changed: Undo's ``stale`` (the ids no longer name
    the latest turn — checked first), then 422 ``not_regenerable`` (a
    fork's copied turn, an automatic one, a turn with no reply, or one that
    would send nothing), Undo's ``behind_summary``, ``files_changed``,
    ``mail_changed``, ``busy``, ``already_generating`` /
    ``automatic_busy``, 409 ``model_unavailable`` (a definite probe), 409
    ``{"error": "attachment_gone", "dropped"}`` (a file or version its
    uploads came from deleted since) and 422 ``images_not_seen``. Every
    exit after the take-back and before the generation starts — a
    pre-flight refusal, a Stop, ``already_generating`` — returns the text
    to the draft (merged) and its uploads unlinked, the body carrying
    ``draft``, ``attachment_ids``, ``attachments`` and ``notices`` beside
    the refusal's ``detail``; anything else raised there keeps the text
    the same way and answers 500 ``regenerate_failed`` with that body. A
    failure or Stop once it runs ends as a send's."""
    conversation = await usable_conversation(conversation_id, identity, db)
    stop = await _claim_preflight(conversation_id, body.send_id)
    taken: _TakenBack | None = None
    try:
        available, reason, endpoint, settings_row = await check_availability(
            request.app, db, conversation
        )
        if available is False or endpoint is None or settings_row is None:
            raise HTTPException(
                status_code=409, detail={"error": "model_unavailable", "reason": reason}
            )
        if stop.is_set():
            # Stopped before anything was taken back: the reply stays.
            if body.stream:
                return StreamingResponse(
                    _sse_single({"type": "cancelled", "kept": True}),
                    media_type="text/event-stream",
                    headers=SSE_HEADERS,
                )
            return JSONResponse(status_code=200, content={"cancelled": True, "kept": True})
        held = hub.get(conversation_id)
        if held is not None and not held.done:
            raise _held_by(held)
        hub.bump(conversation_id)
        try:
            await db.execute("BEGIN IMMEDIATE")
        except aiosqlite.OperationalError:
            raise HTTPException(status_code=503, detail={"error": "busy"}) from None
        try:
            taken = await _regenerate_rows(
                db, request, identity, conversation, conversation_id, body, settings_row
            )
        except BaseException:
            if db.in_transaction:
                await db.rollback()
            raise
    finally:
        if taken is None:
            hub.end_preflight(conversation_id, stop)
    try:
        started = await _regenerate_after(
            request, db, identity, conversation, conversation_id, body, stop, taken
        )
    except Exception as exc:  # noqa: BLE001 — the text is in the draft already
        logger.warning(
            "regenerate of %s failed after its take-back: %s", conversation_id, type(exc).__name__
        )
        returned: turns.Returned | None = None
        with contextlib.suppress(Exception):
            returned = await _store_text(db, conversation_id, taken.content)
        return _regenerate_body(500, {"error": "regenerate_failed"}, returned, taken)
    if not isinstance(started, tuple):
        return started
    turn_plan, generation = started
    return await _answer(db, identity, conversation, turn_plan, generation, taken.content)


async def _regenerate_after(
    request: Request,
    db: aiosqlite.Connection,
    identity: Identity,
    conversation: Mapping[str, Any],
    conversation_id: str,
    body: RegenerateIn,
    stop: asyncio.Event,
    taken: _TakenBack,
) -> Any:
    """Regenerate from its committed take-back to the generation's start:
    the plan and generation, or the response of an exit before it. The
    caller keeps the text if anything here raises; once started, the turn
    owns it."""
    try:
        request.app.state.scheduler.wake()
        back = taken.dropped.mail
        if back:
            scheduler_module.cancel_answering(back.withdrawn)
        project_id = conversation["project_id"]
        if project_id is not None:
            feed.refresh_project(identity.uid, project_id)
            if taken.dropped.files:
                feed.files_changed(identity.uid, project_id)
        else:
            feed.refresh(identity.uid, chats=[conversation_id])
        logger.info(
            "regenerate conversation=%s uid=%s attachments=%d files=%d"
            " mail_withdrawn=%d mail_returned=%d",
            conversation_id,
            identity.uid,
            len(taken.kept),
            sum(len(items) for items in taken.dropped.files.out().values())
            if taken.dropped.files
            else 0,
            len(back.withdrawn) if back else 0,
            len(back.returned) if back else 0,
        )
        try:
            carry = await _waiting_again(db, conversation_id, taken.candidates)
            turn_plan = await turnrun.plan_turn(
                request.app,
                db,
                conversation,
                stop,
                uid=identity.uid,
                content=taken.content,
                attachment_ids=attachments.returned_out(taken.kept, 0)["attachment_ids"],
                carry=carry,
                reasoning_level=taken.level,
                streamed=body.stream,
                keep_draft=True,
                taken_text=taken.content,
                taken_back=taken.notice,
            )
        except turnrun.Refusal as refused:
            return await _regenerate_refused(
                db, conversation_id, refused.status, refused.detail, taken
            )
    finally:
        hub.end_preflight(conversation_id, stop)
    if stop.is_set():
        logger.info("regenerate of %s stopped before it started", conversation_id)
        returned = await _store_text(db, conversation_id, taken.content)
        stopped = {
            "draft": returned.draft or "",
            **attachments.returned_out(taken.kept, taken.context_length),
            "notices": [taken.notice],
        }
        if body.stream:
            return StreamingResponse(
                _sse_single({"type": "cancelled", **stopped}),
                media_type="text/event-stream",
                headers=SSE_HEADERS,
            )
        return JSONResponse(status_code=200, content={"cancelled": True, **stopped})
    try:
        generation = hub.start(
            conversation_id,
            functools.partial(run_turn, turn_plan),
            uid=identity.uid,
            project_id=conversation["project_id"],
            endpoint_id=conversation["endpoint_id"],
            send_id=body.send_id,
        )
    except AlreadyGenerating:
        return await _regenerate_refused(
            db, conversation_id, 409, {"error": "already_generating"}, taken
        )
    return turn_plan, generation


async def _regenerate_refused(
    db: aiosqlite.Connection,
    conversation_id: str,
    status: int,
    detail: Any,
    taken: _TakenBack,
) -> JSONResponse:
    """A Regenerate refused after its take-back: the text back in the draft
    (merged, never claiming it), the uploads as chips, and the notice."""
    returned = await _store_text(db, conversation_id, taken.content)
    return _regenerate_body(status, detail, returned, taken)


def _regenerate_body(
    status: int, detail: Any, returned: turns.Returned | None, taken: _TakenBack
) -> JSONResponse:
    draft = returned.draft if returned is not None else taken.content
    return JSONResponse(
        status_code=status,
        content={
            "detail": detail,
            "draft": draft or "",
            **attachments.returned_out(taken.kept, taken.context_length),
            "notices": [taken.notice],
        },
    )


async def _store_text(
    db: aiosqlite.Connection, conversation_id: str, content: str
) -> turns.Returned:
    for attempt in range(2):
        if db.in_transaction:
            await db.rollback()
        try:
            return await _return_to_draft(db, conversation_id, None, content, claim=False)
        except aiosqlite.OperationalError:
            if attempt:
                raise
    raise AssertionError("unreachable")


async def _waiting_again(
    db: aiosqlite.Connection, conversation_id: str, candidates: Sequence[str]
) -> list[str]:
    """Of the requests the taken-back turn answered or carried, those a send
    may answer again (``mail.plan``: queued or read here)."""
    if not candidates:
        return []
    cursor = await db.execute(
        f"SELECT id FROM mail WHERE id IN ({','.join('?' * len(candidates))})"
        " AND recipient_id = ? AND kind = ? AND state IN (?, ?)",
        (*candidates, conversation_id, mail.REQUEST, mail.QUEUED, mail.READ),
    )
    waiting = {row["id"] for row in await cursor.fetchall()}
    return [mail_id for mail_id in dict.fromkeys(candidates) if mail_id in waiting]


def _regenerated_notice(dropped: turns.Returned) -> dict[str, Any]:
    files = dropped.files.out() if dropped.files else []
    back = dropped.mail
    detail = REGENERATED_DETAIL
    if files:
        detail = f"{detail} {toolloop.file_sentences(files)}".strip()
    return {
        "code": REGENERATED,
        "detail": detail,
        "files": files,
        "mail": {
            "withdrawn": len(back.withdrawn) if back else 0,
            "returned": len(back.returned) if back else 0,
        },
    }


async def _regenerate_rows(
    db: aiosqlite.Connection,
    request: Request,
    identity: Identity,
    conversation: aiosqlite.Row,
    conversation_id: str,
    body: RegenerateIn,
    settings_row: Mapping[str, Any],
) -> _TakenBack:
    """Regenerate's checks and its take-back, in the transaction the route
    holds (it rolls back on any refusal); ``return_turn`` commits it."""
    cursor = await db.execute(
        "SELECT id, role, content, turn_id, origin, reasoning_level,"
        " tool_calls IS NOT NULL AS has_calls, copied_from FROM messages"
        " WHERE conversation_id = ? ORDER BY created_at, rowid",
        (conversation_id,),
    )
    rows = await cursor.fetchall()
    turn = turns.last_turn(rows)
    if not turn or body.user_id != turn[0]["id"]:
        raise HTTPException(status_code=409, detail={"error": "stale"})
    user = turn[0]
    last = turn[-1] if len(turn) > 1 else None
    if last is not None and body.reply_id != last["id"]:
        raise HTTPException(status_code=409, detail={"error": "stale"})
    not_regenerable = HTTPException(status_code=422, detail={"error": "not_regenerable"})
    if last is None or user["copied_from"] is not None or user["origin"] == AUTO:
        raise not_regenerable
    content = user["content"] or ""
    cursor = await db.execute(
        f"SELECT {attachments.ATTACHMENT_ROW}{attachments.LATEST_COLS} FROM attachments a"
        f"{attachments.VERSION_JOIN}{attachments.LATEST_JOIN}"
        " WHERE a.message_id = ? AND a.user_uid = ? ORDER BY a.created_at, a.rowid",
        (user["id"], identity.uid),
    )
    kept = [dict(row) for row in await cursor.fetchall()]
    turn_mail = await mail.turn_mail(db, conversation_id, user["id"])
    comes_back = [p for p in turn_mail.carried if not mail.sender_gone(p) and not p.reminder]
    answers_again = [
        p
        for p in turn_mail.sent
        if p.kind == mail.ANSWER and p.state in (mail.PENDING, mail.QUEUED)
    ]
    if not content.strip() and not kept and not comes_back and not answers_again:
        raise not_regenerable
    user_index = len(rows) - len(turn)
    active = _active_summary(conversation, rows)
    if active is not None:
        cutoff_index = next(i for i, row in enumerate(rows) if row["id"] == active[1])
        if cutoff_index >= user_index:
            raise HTTPException(status_code=422, detail={"error": "behind_summary"})
    if body.files is not None:
        changes = await filestore.turn_changes(db, identity.uid, user["id"])
        if filestore.changes_digest(changes) != body.files:
            raise HTTPException(status_code=409, detail={"error": "files_changed"})
    if body.mail is not None:
        _, digest = _undo_mail(turn_mail)
        if digest != body.mail:
            raise HTTPException(status_code=409, detail={"error": "mail_changed"})
    cursor = await db.execute(
        "SELECT a.id, a.filename, a.source_id, v.entry_id FROM attachments a"
        " JOIN project_file_versions v ON v.owner_uid = a.user_uid AND v.id = a.version_id"
        " WHERE a.message_id = ? AND a.origin IS NULL"
        " AND (v.entry_id IS NULL OR v.hidden_at IS NOT NULL)",
        (user["id"],),
    )
    gone = [row for row in await cursor.fetchall() if row["source_id"] is None]
    if gone:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "attachment_gone",
                "dropped": [
                    {
                        "id": row["id"],
                        "filename": row["filename"],
                        "why": "file_deleted" if row["entry_id"] is None else "version_deleted",
                    }
                    for row in gone
                ],
            },
        )
    if not settings_row["vision"] and any(a["kind"] == "image" for a in kept):
        raise HTTPException(status_code=422, detail="This model can't see images")
    level = user["reasoning_level"]
    if level not in reasoning.config_from_row(settings_row).levels:
        level = None
    candidates = [p.id for p in turn_mail.answered] + [
        p.id for p in turn_mail.carried if p.kind == mail.REQUEST
    ]
    after = [row["id"] for row in turn[1:]]
    owners = await turns.drop_tool_pictures(db, after)
    await db.execute(f"DELETE FROM messages WHERE id IN ({','.join('?' * len(after))})", after)
    if user_index == 0:
        await db.execute(
            "UPDATE conversations SET title = ? WHERE id = ? AND title_origin = 'auto'",
            (await codec.seal_for(db, conversation_id, NEW_CONVERSATION_TITLE), conversation_id),
        )
    dropped = await turns.return_turn(
        db,
        conversation_id,
        user["id"],
        # In the same commit as the delete: until the re-send's own insert
        # takes it out again, the message is in the draft, whatever happens.
        draft=content,
        reason="undone",
        data_dir=request.app.state.settings.data_dir,
        release=owners,
    )
    return _TakenBack(
        content=content,
        level=level,
        kept=kept,
        context_length=int(settings_row["context_length"] or 0),
        candidates=candidates,
        dropped=dropped,
        notice=_regenerated_notice(dropped),
    )


async def _undo_rows(
    db: aiosqlite.Connection,
    request: Request,
    identity: Identity,
    conversation: aiosqlite.Row,
    conversation_id: str,
    body: UndoIn | None,
) -> tuple[list[dict[str, Any]], turns.Returned, Any, list[Any], dict[str, Any]]:
    """Undo's checks and writes, in the transaction the route holds (it
    rolls back on any refusal); ``return_to_draft`` commits it."""
    cursor = await db.execute(
        "SELECT id, role, content, turn_id, origin, tool_calls IS NOT NULL AS has_calls,"
        " copied_from FROM messages WHERE conversation_id = ? ORDER BY created_at, rowid",
        (conversation_id,),
    )
    rows = await cursor.fetchall()
    turn = turns.last_turn(rows)
    if not turn:
        raise HTTPException(status_code=422, detail={"error": "nothing_to_undo"})
    user = turn[0]
    last = turn[-1] if len(turn) > 1 else None
    if body is not None and (
        (body.user_id is not None and body.user_id != user["id"])
        or (body.reply_id is not None and (last is None or body.reply_id != last["id"]))
        or (body.reply_id is None and body.user_id is not None and last is not None)
    ):
        raise HTTPException(status_code=409, detail={"error": "stale"})
    if user["copied_from"] is not None:
        # A fork's copied turn: undo it in the chat it was copied from.
        raise HTTPException(status_code=409, detail={"error": "copied"})
    user_index = len(rows) - len(turn)
    active = _active_summary(conversation, rows)
    if active is not None:
        cutoff_index = next(i for i, row in enumerate(rows) if row["id"] == active[1])
        if cutoff_index >= user_index:
            raise HTTPException(status_code=422, detail={"error": "behind_summary"})
    if body is not None and body.files is not None:
        # What the confirm said the revert would do must still hold.
        changes = await filestore.turn_changes(db, identity.uid, user["id"])
        if filestore.changes_digest(changes) != body.files:
            raise HTTPException(status_code=409, detail={"error": "files_changed"})
    if body is not None and body.mail is not None:
        _, digest = _undo_mail(await mail.turn_mail(db, conversation_id, user["id"]))
        if digest != body.mail:
            raise HTTPException(status_code=409, detail={"error": "mail_changed"})
    cursor = await db.execute(
        f"SELECT {attachments.ATTACHMENT_ROW}{attachments.LATEST_COLS} FROM attachments a"
        f"{attachments.VERSION_JOIN}{attachments.LATEST_JOIN}"
        " WHERE a.message_id = ? AND a.user_uid = ? ORDER BY a.created_at, a.rowid",
        (user["id"], identity.uid),
    )
    returned = [dict(row) for row in await cursor.fetchall()]
    cursor = await db.execute(
        "SELECT context_length FROM model_settings WHERE endpoint_id = ? AND model = ?",
        (conversation["endpoint_id"], conversation["model"]),
    )
    settings_row = await cursor.fetchone()
    context_length = int(settings_row["context_length"]) if settings_row is not None else 0
    automatic = user["origin"] == AUTO
    landed = automatic and await mail.landed(db, user["id"])
    if landed:
        # Its hop, time and changes off its chain, read before its rows go.
        await mail.refund(db, conversation_id, user["id"], owner_uid=identity.uid)
    after = [row["id"] for row in turn[1:]]
    owners: set[str] = set()
    if after:
        # By id, not by turn: a legacy row the migration couldn't place is in
        # the turn by position alone. Its tool pictures go first, in this
        # transaction: the delete would leave them unsent.
        owners = await turns.drop_tool_pictures(db, after)
        await db.execute(f"DELETE FROM messages WHERE id IN ({','.join('?' * len(after))})", after)
    if user_index == 0:
        # Nothing left: the next send is the first message again and titles
        # the conversation — an automatic title only; a typed one stays.
        await db.execute(
            "UPDATE conversations SET title = ? WHERE id = ? AND title_origin = 'auto'",
            (await codec.seal_for(db, conversation_id, NEW_CONVERSATION_TITLE), conversation_id),
        )
    if landed:
        # No draft: what it carried waits for the user again, and a question
        # it answered waits here again — its asker, which keeps the answer it
        # got, told it was taken back.
        dropped = await turns.return_turn(
            db,
            conversation_id,
            user["id"],
            draft=None,
            reason="undone",
            data_dir=request.app.state.settings.data_dir,
            release=owners,
            settle=functools.partial(
                mail.take_back, conversation_id=conversation_id, turn_ids=[user["id"]]
            ),
        )
    elif automatic:
        # Never landed (a rollback that failed): its pending end applied —
        # the give-up tells the asker — or, unknown here, its mail waits
        # for the user.
        end = turns.pending_end(user["id"])
        dropped = await turns.return_turn(
            db,
            conversation_id,
            user["id"],
            draft=None,
            reason="undone",
            carried=turns.REQUEUE if end is not None else turns.RETURNED,
            data_dir=request.app.state.settings.data_dir,
            release=owners,
            settle=end.settle if end is not None else None,
        )
        turns.end_applied(user["id"])
    else:
        dropped = await _return_to_draft(
            db,
            conversation_id,
            user["id"],
            user["content"],
            data_dir=request.app.state.settings.data_dir,
            release=owners,
            reason="undone",
        )
    cursor = await db.execute("SELECT draft FROM conversations WHERE id = ?", (conversation_id,))
    draft_row = await cursor.fetchone()
    row = {
        "draft": draft_row["draft"] if draft_row is not None else None,
        "context_length": context_length,
    }
    return returned, dropped, last, turn, row


@router.post("/conversations/{conversation_id}/messages", status_code=201)
async def send_message(
    conversation_id: str,
    body: MessageSend,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> Any:
    """Send: append the user message and relay the FULL history — content
    only, stored reasoning stripped, unless the row's ``resend_reasoning``
    is set (M3.5: then every stored assistant trace rides as
    ``reasoning_content``); M3: led by a ``system`` message when the
    conversation holds a snapshot — to the pinned model, as one detached
    generation task (see module docstring). Body: ``{content,
    attachment_ids?, reasoning_level?, stream?}`` —
    ``attachment_ids`` (M2, default ``[]``, at most
    ``MAX_ATTACHMENTS_PER_MESSAGE``) names the requester's UNLINKED uploads to
    link to the user message; ``content`` may be ``""`` only when
    ``attachment_ids`` is non-empty, and an attachment-only first message
    titles the conversation from its first filename. ``reasoning_level``
    is a level id of the pinned row — null or omitted means the row's
    ``reasoning_default``, an explicit id outside the row's levels is a 422
    naming them — and selects the request fragment; the RESOLVED id is
    snapshotted onto both message rows as ``reasoning_level``, while
    ``reasoning_enabled`` now records that a trace was received.
    ``stream`` (default false) is snapshotted too (``messages.long_response``
    is history since M5.2: rendered on the rows that carried it, never
    written), and ``stream`` is
    PRESENTATION-ONLY: the engine call always streams
    (``chat_completion_stream``), the flag only picks the response shape
    below. In a chat offered tools the reply may take tool steps first
    (module docstring): the stream then carries ``tool_call``,
    ``tool_result`` and ``step`` events (``streamhub``), every terminal
    carries ``steps`` (the tool steps committed), and an early end —
    ``step_limit`` (with ``limit``), ``loop_guard``, ``out_of_room``,
    ``tool_call_cut_off`` (buffered: 422 ``{error, detail, steps, limit?,
    pictures_exhausted?, pictures_viewed?, only_wrote?, relayed_refusals?,
    draft}``) or
    ``project_mode_off`` (403, the refusal's shape plus ``steps`` and
    ``draft``) — removes the whole turn like a Stop; ``pictures_exhausted``
    on a ``loop_guard`` or ``step_limit`` end that came from asking for
    pictures once the reply had used them up — ``"byte_room"`` (what one
    send can carry) or ``"reply_limit"`` (the most one reply may show) — and
    ``pictures_viewed: true`` on an ``out_of_room`` end of a reply that had
    shown pictures, and ``relayed_refusals`` on a ``step_limit`` end whose
    last request asked for a write again after the reply's writes were
    refused (it carried another chat's words), each ``detail`` worded by
    that. The change limit's end
    keeps the turn instead: a step that calls a write tool after an earlier
    step's results said the reply's file changes were used up (the write
    that took the last one says so) is stored (its writes answered without
    running) and ends the turn with no further request, its last tool row
    carrying ``turn_end`` from the step's own commit — as does the loop
    guard or the step limit tripping on a write once they are used up, told
    or not, before its step (the previous step's last row marked then). The
    turn lands as a success without an answer row: the ``done`` event has
    ``content: ""`` and ``notices: [{code: "changes_limit", detail}]``, and
    the 201 has ``assistant_message: null`` and the same notice in
    ``notices``. The other kept ends land the same way, the notice's code
    ``proposal_repeated``, ``step_limit`` (a reply that proposed) or
    ``messages_limit``; the code is the last row's ``turn_end``.

    ``stream=true`` → ``text/event-stream`` of our event vocabulary
    (``reasoning``/``content`` deltas, then exactly one ``done``, ``error``
    or ``cancelled`` appended only after the DB holds the outcome). Client
    disconnect leaves the generation running; reattach via ``GET …/stream``.

    ``stream=false`` → the task still runs detached (same in-flight state,
    same reattach — a reattaching device sees the deltas live) but the
    response buffers until done: ``{"user_message": {…message fields…},
    "assistant_message": {…, finish_reason}, "notices": [{code, detail}],
    "turn_id", "step_messages": [the step and tool rows between them, tool
    rows clipped as in the detail]}``
    — ``finish_reason: "length"`` is the truncation signal for the client's
    footer; ``notices`` (M3, empty when none) is what the send changed
    about the relayed history, today only ``images_omitted`` (below). On
    SSE the same notices arrive as ``notice`` events, each once, before any
    ``reasoning``/``content`` event. The first successful
    send replaces an automatic title with the user message truncated to
    ``TITLE_MAX_CHARS`` — a typed one (at creation, or a rename that landed
    mid-flight) wins;
    ``updated_at`` bumps; the stored draft clears when it is this send's
    own autosave: NULL, equal to ``draft_seen`` (the client's last-saved
    draft), or a trimmed prefix of the content; when this send's sweep put
    text back on top of such an autosave, only the swept text stays
    (``turns.unclaimed_draft``). Another device's draft stays.

    Failure contract: 422 on empty/whitespace content without attachments,
    on more than ``MAX_ATTACHMENTS_PER_MESSAGE`` ids, or on an image sent to
    a model whose row lacks ``vision``; 404 when any attachment id is missing,
    another user's or already linked (indistinguishable by design) — all
    before anything persists, the link itself happening in the user
    message's transaction. M3 fit re-check, after the availability probe
    and still before any insert: the history as it will be sent (this turn
    reckoned as the meter does (``upstream.prompt_size``, M5.2: the latest
    reply's measured ``prompt_tokens`` plus the estimate — text by ``chars //
    4``, replayed traces likewise, each image the model's
    ``attachments.picture_cost`` — of the reply itself and the new turn; the
    whole-payload estimate without a measurement) must fit ``context_length
    − (max_output_tokens + CLAMP_MARGIN_TOKENS)`` of the CURRENT row → 422
    whose detail is the object ``{"error": "context_overflow", "estimate",
    "room", "context_length", "reserved"}`` (M4; the client renders it with
    a Compact action). One cap since M5.2, reserved WITH the margin, so an
    admitted send gets its whole cap on the wire — the clamp no longer
    degrades it. History
    images under a row that lost ``vision`` are omitted, not refused (see
    ``_history_message``), and reported once per send as the
    ``images_omitted`` notice. 409
    ``{"error": "already_generating"}`` while a generation is in flight (one
    per conversation, a compaction included), or ``{"error":
    "automatic_busy", "generation_id", "for"}`` while an automatic reply
    holds it past the point of giving way (one that has written nothing is
    stopped for the send, ``_claim_preflight``); 409 ``{"error":
    "model_unavailable", reason}`` when the pinned model is DEFINITIVELY
    down (checked before anything persists; M4: an inconclusive probe lets
    the send proceed — the request itself is the better probe). Any
    failure DURING the generation deletes the just-persisted user message and
    writes the content back to ``conversations.draft`` — rollback-to-draft,
    both halves server-side; a draft another device saved mid-flight is
    prepended to, never overwritten, and every terminal's ``draft`` is the
    draft as that merge stored it (``turns.Returned.draft``). Upstream failures surface as 502
    ``{"error", "status", "code", "detail", "draft"}`` (non-streaming) or the
    ``error`` event (streaming), fields per ``_upstream_failure``: ``detail``
    is generic — upstream bodies are never relayed (they can echo the prompt
    or request headers) — ``code`` is a gateway's reason token when a
    rejection carried one, and a timeout is NAMED: ``upstream_timeout``
    ("the model was reached but did not answer in time") for the idle gap
    between chunks — needs a positive ``BUNGALOW_UPSTREAM_TIMEOUT_S``; 0,
    the default, unbounds generation — versus ``upstream_unreachable`` for
    the always-on connect timeout (``upstream.CONNECT_TIMEOUT_S``, fires at
    any setting: the host never answered). On success the assistant row
    and the ``done`` event carry ``prompt_tokens`` — the engine's
    ``usage.prompt_tokens``, requested via ``stream_options`` when the
    endpoint's ``send_include_usage`` is set; null when it never arrived.
    Other failures roll back the same way, then re-raise (500) on the
    non-streaming path — except a conversation deleted mid-send (a DELETE
    landing inside this route's pre-flight window registers no generation for
    the delete's wind-down to cancel; the task's INSERT then hits the FK),
    which surfaces as the ``error: "conversation_gone"`` event (streaming) or
    a 404 (non-streaming), never a 500 — and an upload claimed by a
    concurrent send between this route's check and the task's link
    (``AttachmentUnavailable``), which surfaces as the ``error:
    "attachment_unavailable"`` event (streaming) or the same 404 the
    pre-flight check gives (non-streaming). A cancel (``POST …/cancel``) rolls
    back the same way and terminates the stream with the ``cancelled`` event;
    the buffered ``stream=false`` response settles as 200
    ``{"cancelled": true, "draft"}``.

    The notes, answers and notices from other chats of the project waiting
    here ride this turn (a project chat only): as many as fit after the
    send itself, in arrival order, labelled and fenced before the text
    (``mail.render_turn_text``); the rest keep waiting, said once as the
    ``mail_left_waiting`` notice (``{code, detail, count}``). They never
    refuse the send: the fit check above leaves them out. A request never
    rides a send not made for it: ``carry`` names the requests the send
    answers — Answer or Answer with a note… on one waiting here (carried
    itself), Send now on one this chat took up whose answers have arrived
    (they are carried, with a reminder of the question: restating it when
    it has been summarized since, else pointing at it) — and
    what those need rides first and must fit (422 ``{"error":
    "mail_does_not_fit", "waiting", "answering": true}`` otherwise), an
    arrived answer too long for the window riding as its label alone,
    saying it was left out (the ``mail_left_out`` notice). They are the
    turn's targets: a request it sends is recorded against them, and when
    it lands its text goes back to each asker as the answer once nothing
    holds that request (``mail.land_turn``). A carried id that is no request of the caller's
    to this chat is 404; a note 422 ``{"error": "not_a_request"}``; one no
    longer waiting 409 ``{"error": "request_unavailable", reason}``, and
    one that went between this check and the insert the
    ``request_unavailable`` error (buffered: 409 ``{"error":
    "request_unavailable", "draft"}``), nothing written. ``content`` may be
    ``""`` with no attachments when the send carries something: 422
    ``{"error": "mail_does_not_fit", "waiting"}`` when nothing that waits
    fits, and — when what it was to carry was dismissed or taken between
    this check and the insert — the ``mail_unavailable`` error (buffered:
    409 ``{"error": "mail_unavailable", "draft"}``), nothing written. The
    201's ``user_message`` carries ``origin``, ``mail`` (the pieces it
    carried), ``answers`` and ``left_waiting`` (``_message_out``) and each
    step's tool row ``sent`` (what its send_message call stored, as it
    stands once the turn landed); the stream's ``tool_result`` carries
    ``sent`` too, as it stood at its step (``pending``).

    A pre-flight sweep that took an earlier unfinished reply back
    (``_swept_notice``) is said on every answer that follows it: the
    ``earlier_reply_undone`` notice first in the stream, or in the 201's
    ``notices``; a terminal the stream sends before that notice (``cancelled``,
    ``conversation_changed`` and the other errors that can come first)
    carries ``notices: [it]``, and so does every other buffered body and
    every refusal after the sweep, beside its unchanged ``detail``.
    """
    conversation = await usable_conversation(conversation_id, identity, db)
    content = body.content.strip()
    # Duplicates collapse (the same upload listed twice is one attachment);
    # the list's order is not kept — payloads and the upstream history
    # present attachments in upload order.
    attachment_ids = list(dict.fromkeys(body.attachment_ids))
    carry = list(dict.fromkeys(body.carry))
    in_project = conversation["project_id"] is not None
    # A send with nothing typed or attached goes only to carry what waits
    # here: the requests it answers, or the mail waiting for any message.
    if (
        not content
        and not attachment_ids
        and not carry
        and not (in_project and await mail.waiting(db, conversation_id))
    ):
        raise HTTPException(status_code=422, detail="content must not be empty")

    # Registered with the last check, before the sweep or any other await,
    # so a send or Compact arriving meanwhile sees this one and no automatic
    # reply starts here. A Stop during the pre-flight (the sweep, the claim,
    # the availability probe, the fit check) has no generation to cancel
    # yet; it marks this instead.
    stop = await _claim_preflight(conversation_id, body.send_id)
    try:
        # The pre-flight every turn takes (``turnrun.plan_turn``): a turn left
        # unfinished goes back to the draft before anything is read, so no
        # send replays a half turn (what that did to its files rides the first
        # notice), then the checks, the probe and the fit.
        turn_plan = await turnrun.plan_turn(
            request.app,
            db,
            conversation,
            stop,
            uid=identity.uid,
            content=content,
            attachment_ids=attachment_ids,
            carry=carry,
            reasoning_level=body.reasoning_level,
            streamed=body.stream,
            draft_seen=body.draft_seen,
            keep_draft=body.keep_draft,
        )
    except turnrun.Refusal as refused:
        exc = HTTPException(status_code=refused.status, detail=refused.detail)
        if refused.earlier is None:
            raise exc from None
        return _refused_after_sweep(exc, refused.earlier)
    finally:
        hub.end_preflight(conversation_id, stop)
    earlier, noted, streamed = turn_plan.earlier, turn_plan.noted, turn_plan.streamed
    if stop.is_set():
        # A Stop landed during the pre-flight: nothing is registered or
        # persisted yet, so the message simply goes back to the draft.
        logger.info("send to %s stopped before it started", conversation_id)
        returned = await _return_to_draft(
            db,
            conversation_id,
            None,
            content,
            seen=turn_plan.draft_seen,
            swept=turn_plan.swept_text,
        )
        kept = returned.draft or ""
        stopped = {"type": "cancelled", "draft": kept, **noted}
        if streamed:
            return StreamingResponse(
                _sse_single(stopped), media_type="text/event-stream", headers=SSE_HEADERS
            )
        return JSONResponse(
            status_code=200, content={"cancelled": True, "draft": kept, **noted}
        )

    try:
        generation = hub.start(
            conversation_id,
            functools.partial(run_turn, turn_plan),
            uid=identity.uid,
            project_id=conversation["project_id"],
            endpoint_id=conversation["endpoint_id"],
            send_id=body.send_id,
        )
    except AlreadyGenerating:
        refused = HTTPException(status_code=409, detail={"error": "already_generating"})
        if earlier is not None:
            return _refused_after_sweep(refused, earlier)
        raise refused from None

    return await _answer(db, identity, conversation, turn_plan, generation, content)


async def _answer(
    db: aiosqlite.Connection,
    identity: Identity,
    conversation: aiosqlite.Row,
    turn_plan: turnrun.TurnPlan,
    generation: Generation,
    content: str,
) -> Any:
    """A started turn's response: the stream, or the buffered body once it
    ends (a send's and a Regenerate's alike)."""
    earlier, noted, streamed = turn_plan.earlier, turn_plan.noted, turn_plan.streamed
    notices, late_notices, holder = turn_plan.notices, turn_plan.late_notices, turn_plan.holder

    if streamed:
        return StreamingResponse(
            _sse_frames(generation, 0, _stream_guard(conversation["project_id"])),
            media_type="text/event-stream",
            headers=SSE_HEADERS,
        )

    # Asked again once it ends, whatever the end: a locked project shows
    # nothing more here. What it came to is stored.
    project_id = conversation["project_id"]
    unlocked = (
        keyring.still_unlocked(project_id) if codec.is_encrypted(project_id) else lambda: True
    )
    outcome: dict[str, Any] | None = None
    async for event in generation.subscribe():
        outcome = event
    if not unlocked():
        raise keyring.ProjectLocked(project_id)
    if outcome is not None and outcome.get("type") == "done" and "assistant_message" in holder:
        step_messages = holder.get("step_messages", [])
        await _latest_changes(db, identity.uid, conversation["project_id"], step_messages)
        await _latest_mail(db, conversation["id"], holder["user_message"], step_messages)
        kept_notice = holder.get("kept_notice")
        return {
            "user_message": holder["user_message"],
            "assistant_message": holder["assistant_message"],
            "notices": notices + late_notices + ([kept_notice] if kept_notice else []),
            "turn_id": holder["user_message"]["id"],
            "step_messages": step_messages,
        }
    steps = (outcome or {}).get("steps", 0)
    if generation.cancelled or (outcome is not None and outcome.get("type") == "cancelled"):
        # The buffered twin of the "cancelled" event; the flag alone also
        # settles a cancel that landed before any event could be appended.
        return JSONResponse(
            status_code=200,
            content={
                "cancelled": True,
                "draft": (outcome or {}).get("draft", content),
                "steps": steps,
                **_dropped_of(outcome),
                **noted,
            },
        )
    if outcome is not None and outcome.get("error") == "conversation_gone":
        # The delete race classified in the task: the buffered response says
        # what any other route says about a conversation that no longer
        # exists — a 404, not a 500.
        gone = HTTPException(status_code=404, detail="conversation not found")
        if earlier is not None:
            return _refused_after_sweep(gone, earlier)
        raise gone
    if outcome is not None and outcome.get("error") == "conversation_changed":
        # M8.2: an Undo moved the conversation under this send; the message
        # is the caller's again, nothing was persisted.
        return JSONResponse(
            status_code=409,
            content={
                "error": "conversation_changed",
                "draft": (outcome or {}).get("draft", content),
                **noted,
            },
        )
    if outcome is not None and outcome.get("error") == "mail_unavailable":
        # The notes it was to carry went meanwhile; it had nothing else.
        return JSONResponse(
            status_code=409,
            content={
                "error": "mail_unavailable",
                "draft": outcome.get("draft", content),
                **noted,
            },
        )
    if outcome is not None and outcome.get("error") == "request_unavailable":
        # A request it answers went meanwhile; nothing was written.
        return JSONResponse(
            status_code=409,
            content={
                "error": "request_unavailable",
                "draft": outcome.get("draft", content),
                **noted,
            },
        )
    if outcome is not None and outcome.get("error") == "attachment_unavailable":
        # The in-task claim re-check lost a race: the same 404 the route's
        # own check answers, not a 500.
        missing = HTTPException(status_code=404, detail="attachment not found")
        if earlier is not None:
            return _refused_after_sweep(missing, earlier)
        raise missing
    if outcome is not None and outcome.get("error") == "images_over_budget":
        # M8.10: the budget shrank under a queued send — the route's own 422
        # shape, with the draft the task returned.
        return JSONResponse(
            status_code=422,
            content={
                "detail": {
                    "error": "images_over_budget",
                    "image_bytes": outcome.get("image_bytes"),
                    "max_image_bytes": outcome.get("max_image_bytes"),
                },
                "draft": outcome.get("draft", content),
                "steps": steps,
                **_dropped_of(outcome),
                **noted,
            },
        )
    if outcome is not None and outcome.get("error") in toolloop.LIMIT_ENDS:
        # A tool turn's early end: removed whole, the draft returned.
        return JSONResponse(
            status_code=422,
            content={
                "error": outcome["error"],
                "detail": outcome.get("detail", ""),
                "steps": steps,
                **({"limit": outcome["limit"]} if "limit" in outcome else {}),
                **(
                    {"pictures_exhausted": outcome["pictures_exhausted"]}
                    if outcome.get("pictures_exhausted")
                    else {}
                ),
                **({"pictures_viewed": True} if outcome.get("pictures_viewed") else {}),
                **({"only_wrote": True} if outcome.get("only_wrote") else {}),
                **({"repeated": outcome["repeated"]} if "repeated" in outcome else {}),
                **(
                    {"relayed_refusals": outcome["relayed_refusals"]}
                    if outcome.get("relayed_refusals")
                    else {}
                ),
                "draft": outcome.get("draft", content),
                **_dropped_of(outcome),
                **noted,
            },
        )
    if outcome is not None and outcome.get("error") == toolloop.PROJECT_MODE_OFF:
        # Project Mode went off between two steps: the refusal every project
        # route gives while it is off, with the turn's draft.
        return JSONResponse(
            status_code=403,
            content={
                "error": modes.OFF_ERROR,
                "message": modes.OFF_MESSAGE,
                "detail": outcome.get("detail", ""),
                "steps": steps,
                "draft": outcome.get("draft", content),
                **_dropped_of(outcome),
                **noted,
            },
        )
    if outcome is not None and outcome.get("error") in (
        "upstream_unreachable",
        "upstream_timeout",
        "upstream_rejected",
        "upstream_failed",
    ):
        return JSONResponse(
            status_code=502,
            content={
                "error": outcome["error"],
                "status": outcome.get("status"),
                "code": outcome.get("code"),
                "detail": outcome.get("detail", ""),
                "draft": outcome.get("draft", content),
                "steps": steps,
                **_dropped_of(outcome),
                **noted,
            },
        )
    exception = holder.get("exception")
    rolled = _dropped_of(outcome)
    if exception is not None and ("files" in rolled or "files_pending" in rolled or noted):
        # An internal failure whose turn had changed files, or after a sweep
        # that did: what became of them, not a bare 500.
        full = (outcome or {}).get("error") == "disk_full"
        return JSONResponse(
            status_code=507 if full else 500,
            content={
                "error": "disk_full" if full else "internal",
                "detail": diskfull.MESSAGE if full else "generation failed",
                "steps": steps,
                "draft": (outcome or {}).get("draft", content),
                **rolled,
                **noted,
            },
        )
    if exception is not None:
        raise exception
    failed = HTTPException(status_code=500, detail="generation failed")
    if earlier is not None:
        return _refused_after_sweep(failed, earlier)
    raise failed


@router.post("/conversations/{conversation_id}/compact", status_code=202)
async def compact_conversation(
    conversation_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
    body: CompactIn | None = None,
) -> Any:
    """Compact: summarize the older turns with the pinned model and
    store the summary, so later sends carry the summary block instead of
    those turns (``_assemble_history``). Owner only (404 otherwise); the
    optional body is ``{send_id}``, as a send's. No message row is touched
    — the transcript stays whole.

    A compaction is a GENERATION: it takes the conversation's in-flight
    slot (``hub.start(kind="compaction")`` — sends answer 409 meanwhile,
    ``generating`` / ``generating_since`` / ``generating_kind`` show it on
    every device, ``POST …/cancel`` aborts it), so this route answers 202
    ``{"ok": true}`` as soon as the task is registered and the client
    follows ``GET …/stream`` or the detail. The task emits no
    ``reasoning``/``content`` events; it ends with ``{"type": "compacted",
    "upto_message_id", "created_at", "kept_exchanges"}`` after the write commits, or the
    usual ``error`` event (``_upstream_failure`` fields, no ``draft``), or
    ``cancelled`` (no ``draft``). Nothing is written on error or cancel; on
    success ``summary``, ``summary_upto_message_id`` and
    ``summary_created_at`` land in ONE transaction. The ``compacted`` event
    carries ``kept_exchanges``, the rung that ran.

    Refusals, cheapest first and before any upstream call: 409 ``{"error":
    "already_generating"}`` (or ``automatic_busy``, as a send's) while a
    generation is in flight; then the plan
    (M5.3, ``_compaction_plan`` against the pinned row — the cutoff ladder:
    the last two exchanges kept when a summary budget remains beside them,
    else one, else none) — 422 ``{"error": "nothing_to_compact"}`` when it
    is blocked ``too_short`` / ``unchanged``, 422 ``context_overflow`` (the
    last examined rung's request as the estimate) when ``no_room``; then the
    availability probe — 409 ``{"error": "model_unavailable", "reason"}``
    on a definitive False (an inconclusive probe proceeds, like a send);
    then the plan again against the row the probe returned, so the request
    sent is the one the plan sized. Sizing by the plan refuses before
    anything is transmitted: the summarization request is the largest a
    conversation ever sends, so an admin who lowers ``context_length``
    under a grown conversation would otherwise make Compact — the remedy the
    send's own overflow notice offers — a guaranteed upstream rejection.

    The summarization request: the system prompt and the EXISTING summary
    block (a recompaction folds the old summary in), every turn after the
    old cutoff up to and including the new one (traces replayed when the
    row replays, attachments as on a send — the REAL assembly, sized by its
    estimate-only twin), then a final user message with
    ``compaction.SUMMARY_INSTRUCTION`` — sent non-streaming at the row's
    LOWEST reasoning level (``reasoning.lowest_level``) with the plan's
    budget as an explicit ``output_cap`` (M5.3; the default level under the
    chat cap through M5.2). The reply's content (reasoning discarded, inline
    think stripped) is the summary.
    Two replies are failures rather than summaries (``upstream_rejected``
    with the 200 status and a detail saying which), and neither is written:
    empty content, and one the cap CUT OFF (``finish_reason: "length"``) —
    a half-sentence stored here would stand in for the covered turns for
    good, since a recompaction needs the cutoff to move and no route clears
    a summary.

    A pre-flight sweep that took an earlier unfinished reply back rides the
    stream as its first event (the ``earlier_reply_undone`` notice); every
    refusal after the sweep, and a pre-flight Stop's ``{cancelled}``,
    carries it as ``notices: [it]`` beside its unchanged ``detail``.
    """
    conversation = await usable_conversation(conversation_id, identity, db)
    # Registered with the last check, before the sweep, as the send's is. A
    # Stop during the pre-flight (the sweep, the plan's estimates, the
    # availability probe) has no generation to cancel yet; it marks this
    # instead.
    send_id = body.send_id if body is not None else None
    stop = await _claim_preflight(conversation_id, send_id)
    try:
        # An unfinished turn goes back to the draft first, so no seam falls on it.
        earlier = await turnrun.swept_notice(request.app, db, conversation_id)
        usage = await _usage_on(db, conversation["endpoint_id"])
    except turnrun.Refusal as refused:
        hub.end_preflight(conversation_id, stop)
        raise HTTPException(status_code=refused.status, detail=refused.detail) from None
    except BaseException:
        hub.end_preflight(conversation_id, stop)
        raise
    try:
        cursor = await db.execute(
            f"SELECT {_METER_COLUMNS} FROM messages WHERE conversation_id = ?"
            " ORDER BY created_at, rowid",
            (conversation_id,),
        )
        message_rows = await cursor.fetchall()
        summary = _active_summary(conversation, message_rows)
        data_dir = request.app.state.settings.data_dir
        # The cheap refusals first, planned against the pinned row alone (a
        # row-less conversation has no plan; the availability probe's 409 says
        # so below).
        cursor = await db.execute(
            "SELECT * FROM model_settings WHERE endpoint_id = ? AND model = ?",
            (conversation["endpoint_id"], conversation["model"]),
        )
        planned_row = await cursor.fetchone()
        if planned_row is not None:
            chosen, _, _ = await _compaction_plan(
                db, conversation, planned_row, message_rows, summary, data_dir, usage=usage
            )
            if chosen.blocked == "no_room":
                # One pass cannot compact this conversation: even the lowest
                # rung's request, or its budget, does not fit. The typed refusal
                # the client renders for the send's overflow — Compact IS the
                # remedy there, so the client shows a plain notice instead.
                reserved = _reserved(planned_row)
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "context_overflow",
                        "estimate": chosen.estimate,
                        "room": int(planned_row["context_length"]) - reserved,
                        "context_length": int(planned_row["context_length"]),
                        "reserved": reserved,
                    },
                )
            if chosen.blocked is not None:
                raise HTTPException(status_code=422, detail={"error": "nothing_to_compact"})

        available, reason, endpoint, settings_row = await check_availability(
            request.app, db, conversation
        )
        if available is False or endpoint is None or settings_row is None:
            raise HTTPException(
                status_code=409, detail={"error": "model_unavailable", "reason": reason}
            )
        endpoint_row = dict(endpoint)
        model_settings = dict(settings_row)
        config = reasoning.config_from_row(settings_row)
        http_client = request.app.state.http
        # Planned again against the row the probe returned: the request sent
        # must be the one the plan sized.
        collected: list[Any] = []
        chosen, request_kwargs, image_bytes = await _compaction_plan(
            db,
            conversation,
            settings_row,
            message_rows,
            summary,
            data_dir,
            usage=usage,
            build_request=True,
            collect=collected,
        )
        if chosen.blocked == "no_room":
            reserved = _reserved(settings_row)
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "context_overflow",
                    "estimate": chosen.estimate,
                    "room": int(settings_row["context_length"]) - reserved,
                    "context_length": int(settings_row["context_length"]),
                    "reserved": reserved,
                },
            )
        if chosen.blocked is not None or chosen.cutoff_id is None:
            raise HTTPException(status_code=422, detail={"error": "nothing_to_compact"})
        cutoff_id = chosen.cutoff_id
        kept_exchanges = chosen.kept
        budget = chosen.budget
        # The request runs at the row's LOWEST reasoning level with its own
        # budget through the explicit output_cap path. The plan vouched it fits:
        # budget <= min(cap, C − prompt − margin) AND what the RESULT must leave
        # room for (compaction.plan's third ceiling), and >= SUMMARY_MIN_TOKENS.
        summary_level = reasoning.lowest_level(config)

        missing = (0, 0)
        if collected and image_bytes <= sendgate.gate.max_image_bytes():
            # As on a send: pictures a restore took are made again before
            # admission, and the gate weighs what is on disk.
            remade = await copies.remake(
                request.app,
                identity.uid,
                collected,
                min_free_bytes=await _min_free_bytes(request.app, db),
                stop=stop,
            )
            image_bytes += _drift(collected, remade)
            missing = (remade.missing_attachments, remade.missing_viewed)
        weight = sendgate.weight_of(image_bytes)
        if image_bytes > sendgate.gate.max_image_bytes():
            # M8.10: a conversation whose images exceed one send's budget can
            # still be compacted — it is the way out — with its images as notes
            # (the non-vision shape), so the summary is written from the text.
            assert request_kwargs is not None  # build_request=True above
            request_kwargs = {**request_kwargs, "vision": False}
            weight = 0
            missing = (0, 0)
            logger.warning(
                "compaction of %s sends %d image bytes as notes: over the send budget",
                conversation_id, image_bytes,
            )
    except HTTPException as exc:
        if earlier is None:
            raise
        return _refused_after_sweep(exc, earlier)
    finally:
        hub.end_preflight(conversation_id, stop)
    noted: dict[str, Any] = {"notices": [earlier]} if earlier is not None else {}
    if stop.is_set():
        # A Stop landed during the pre-flight: nothing was registered or
        # written, so there is nothing to roll back.
        logger.info("compaction of %s stopped before it started", conversation_id)
        return {"cancelled": True, **noted}

    async def compact(generation: Generation) -> None:
        conn: aiosqlite.Connection | None = None
        held = 0
        # Whether the stream has carried the sweep's notice (see the send's).
        announced = earlier is None
        try:
            try:
                assert request_kwargs is not None  # build_request=True above
                if earlier is not None:
                    await generation.append({"type": "notice", **earlier})
                    announced = True
                if any(missing):
                    await generation.append(
                        {"type": "notice", **attachments_missing_notice(*missing)}
                    )
                # M8.9: the gate (with the queued notice), then the REAL
                # assembly on this task's own connection (it reads every
                # image the request carries); held until the task ends.
                held = await _admit(generation, weight)
                conn = await connect(db_path(data_dir))
                request_messages, _, _ = await _assemble_history(
                    conn, conversation_id, data_dir, **request_kwargs
                )
                # M8.10: handed over, not shared — the client drops the
                # images once the body is sent, and this frame must not be
                # what keeps them for the whole summary generation.
                handover = [request_messages]
                del request_messages
                pending = _pending_noter(generation)
                try:
                    result = await upstream.chat_completion(
                        endpoint_row,
                        model_settings,
                        handover.pop(),
                        client=http_client,
                        reasoning_level=summary_level,
                        output_cap=budget,
                    )
                finally:
                    pending.cancel()
                text = (result.get("content") or "").strip()
                if not text:
                    raise compaction.EmptySummary
                if result.get("finish_reason") in ("length", upstream.CUT):
                    raise compaction.TruncatedSummary
                # Persistence barrier: from here hub.cancel refuses, so the
                # write below cannot be torn apart.
                generation.begin_persist()
                created_at = _now()
                cursor = await conn.execute(
                    "UPDATE conversations SET summary = ?, summary_upto_message_id = ?,"
                    " summary_created_at = ? WHERE id = ?",
                    (
                        await codec.seal_for(conn, conversation_id, text),
                        cutoff_id,
                        created_at,
                        conversation_id,
                    ),
                )
                if cursor.rowcount == 0:
                    # Deleted mid-compaction: nothing to write to, nothing
                    # to roll back — the delete-race terminal, not a crash.
                    await conn.rollback()
                    logger.info(
                        "compaction for conversation %s stopped: conversation deleted",
                        conversation_id,
                    )
                    await generation.append(
                        {
                            "type": "error",
                            "error": "conversation_gone",
                            "status": None,
                            "code": None,
                            "detail": "conversation was deleted",
                        }
                    )
                    return
                await conn.commit()
                logger.info(
                    "compaction for conversation %s wrote a summary (%d chars; kept %d"
                    " exchanges, budget %d at level %s)",
                    conversation_id,
                    len(text),
                    kept_exchanges,
                    budget,
                    summary_level,
                )
                await generation.append(
                    {
                        "type": "compacted",
                        "upto_message_id": cutoff_id,
                        "created_at": created_at,
                        "kept_exchanges": kept_exchanges,
                    }
                )
            except asyncio.CancelledError:
                generation.settle()
                if generation.cancelled:
                    await generation.append({"type": "cancelled", **({} if announced else noted)})
                raise
            except (upstream.UpstreamUnreachable, upstream.UpstreamRejected) as err:
                generation.settle()
                await generation.append({"type": "error", **_upstream_failure(err)})
            except (compaction.EmptySummary, compaction.TruncatedSummary) as err:
                generation.settle()
                await generation.append(
                    {
                        "type": "error",
                        "error": "upstream_rejected",
                        "status": 200,
                        "code": None,
                        "detail": (
                            "the model's summary was cut off at the length limit"
                            if isinstance(err, compaction.TruncatedSummary)
                            else "the model returned an empty summary"
                        ),
                    }
                )
            except sendgate.OverBudget:
                generation.settle()
                # M8.10: the budget shrank under a queued compaction; a retry
                # takes the notes path the pre-check now chooses.
                await generation.append(
                    {
                        "type": "error",
                        "error": "images_over_budget",
                        "status": None,
                        "detail": "the conversation's images exceed the send budget; compact again",
                    }
                )
            except Exception as exc:  # noqa: BLE001 — the task must end with a terminal event
                generation.settle()
                logger.error(
                    "compaction for conversation %s failed: %s",
                    conversation_id,
                    type(exc).__name__,
                )
                await generation.append(
                    {
                        "type": "error",
                        "error": "internal",
                        "status": None,
                        "code": None,
                        "detail": "compaction failed",
                    }
                )
        finally:
            if held:
                sendgate.gate.release(held)
            if conn is not None:
                await conn.close()

    try:
        hub.start(
            conversation_id,
            compact,
            kind="compaction",
            uid=identity.uid,
            project_id=conversation["project_id"],
            endpoint_id=conversation["endpoint_id"],
            send_id=send_id,
        )
    except AlreadyGenerating:
        refused = HTTPException(status_code=409, detail={"error": "already_generating"})
        if earlier is not None:
            return _refused_after_sweep(refused, earlier)
        raise refused from None
    return {"ok": True}
