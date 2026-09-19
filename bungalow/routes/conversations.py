"""Conversation CRUD, availability, drafts, and the send/stream surface.

Isolation rule: every query here is filtered by ``identity.uid`` in the shared
ownership helper — a conversation belonging to another user is
indistinguishable from a missing one (404, never 403).

Send architecture: EVERY send runs as a detached ``streamhub.Generation`` task
that owns the whole outcome (persistence, rollback-to-draft) on its OWN DB
connection; the request-scoped connection dies with the HTTP request and is
never used inside the task. HTTP clients are pure subscribers: the streaming
response, the non-streaming response, and any reattaching device all just
replay-and-follow the same event buffer. A closed tab must not lose a
response.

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
uploads stay fetchable and re-sendable.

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
"""


import asyncio
import json
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiosqlite
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, field_validator

from bungalow import attachments, compaction, reasoning, sendgate, upstream
from bungalow.availability import check_availability
from bungalow.db import DbConnection, connect, db_path
from bungalow.identity import CurrentUser, Identity
from bungalow.log import logger
from bungalow.routes.prompts import PromptIn
from bungalow.streamhub import AlreadyGenerating, Generation, hub

router = APIRouter(prefix="/api")

# Placeholder title until the first successful send sets the real one.
NEW_CONVERSATION_TITLE = "New conversation"
# Bounds auto-generated titles at first send and renames alike (M3.5 for the
# latter: a persisted string is re-served on every list).
TITLE_MAX_CHARS = 60
# The composer draft is the largest string a user persists; it rides
# every detail GET, so it is bounded here and not only by the body cap.
DRAFT_MAX_CHARS = 64000
# Uploads one message may link; a longer list is a 422.
MAX_ATTACHMENTS_PER_MESSAGE = 8

# SSE responses must never be cached or transformed by an intermediary.
SSE_HEADERS = {"Cache-Control": "no-store"}

# History assembly under a model row without ``vision``: what replaces each
# image part inside its turn's text, and the once-per-send notice.
IMAGE_OMITTED_NOTE = "[image omitted: this model can't see images]"
PDF_OMITTED_NOTE = "[PDF omitted: this model can't see images, and a PDF is sent as page images]"
IMAGES_OMITTED_NOTICE = {
    "code": "images_omitted",
    "detail": "images in this conversation are no longer sent: the model can't see images",
}


class AttachmentUnavailable(Exception):
    """An upload the send named was gone or already claimed when the
    generation task tried to link it (``_link_attachments``): the route's
    check ran earlier, on another connection. A lost race, not a crash — the
    generation task gives it its own terminal event rather than the generic
    ``internal`` one."""


class ConversationCreate(BaseModel):
    endpoint_id: str
    model: str
    # The snapshot the client resolved (a preset, an own custom, or a
    # one-off) — same bounds as the library; saving it there is a separate
    # POST /api/prompts by the client. None = no system prompt.
    system_prompt: PromptIn | None = None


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

    @field_validator("draft")
    @classmethod
    def _draft_bounds(cls, value: str | None) -> str | None:
        if value is not None and len(value) > DRAFT_MAX_CHARS:
            raise ValueError(f"draft must be at most {DRAFT_MAX_CHARS} characters")
        return value


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _conversation_out(row: aiosqlite.Row | dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "endpoint_id": row["endpoint_id"],
        "model": row["model"],
        "title": row["title"],
        "system_prompt_name": row["system_prompt_name"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _message_out(
    row: aiosqlite.Row | dict[str, Any],
    attachment_rows: Iterable[aiosqlite.Row | dict[str, Any]] = (),
) -> dict[str, Any]:
    return {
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
    }


def _row_field(row: aiosqlite.Row | Mapping[str, Any], key: str) -> Any:
    # A stored row or the not-yet-stored new turn (a plain mapping without
    # every column); sqlite Rows raise IndexError for a missing key.
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


async def _conversation_attachments(
    conn: aiosqlite.Connection, conversation_id: str
) -> dict[str, list[aiosqlite.Row]]:
    """Linked attachments of every message in the conversation, grouped by
    message id, in upload order (``created_at, rowid`` — the one order every
    payload and the upstream history use). ONE query for the whole history:
    the detail route and history assembly both need every message's rows,
    so a per-message lookup would be N+1. ``token_estimate`` rides along for
    the meter's estimate path, which charges it instead of reading the file
    (``_history_message`` under ``estimate_only``)."""
    cursor = await conn.execute(
        "SELECT a.id, a.message_id, a.kind, a.filename, a.mime, a.size, a.stored_path,"
        " a.token_estimate, a.source_id, a.page FROM attachments a"
        " JOIN messages m ON m.id = a.message_id"
        " WHERE m.conversation_id = ? ORDER BY a.created_at, a.rowid",
        (conversation_id,),
    )
    grouped: dict[str, list[aiosqlite.Row]] = {}
    for row in await cursor.fetchall():
        grouped.setdefault(row["message_id"], []).append(row)
    return grouped


async def _claimable_attachments(
    db: aiosqlite.Connection, uid: str, attachment_ids: list[str]
) -> list[aiosqlite.Row]:
    """The requester's UNLINKED uploads for ``attachment_ids`` (deduplicated
    by the caller), in upload order — or 404. An id that is missing, another
    user's, or already linked to a message gets the same answer: not-found
    and not-yours must be indistinguishable (isolation rule). M8.6: a
    document id brings its unlinked pages along (``source_id``), so a send
    names the PDF once and the pages ride with it — the caller links every
    row returned here. Read-only: the claim itself is ``_link_attachments``,
    inside the send transaction."""
    if not attachment_ids:
        return []
    placeholders = ",".join("?" * len(attachment_ids))
    cursor = await db.execute(
        "SELECT * FROM attachments WHERE user_uid = ? AND message_id IS NULL"
        f" AND id IN ({placeholders}) ORDER BY created_at, rowid",
        (uid, *attachment_ids),
    )
    rows = list(await cursor.fetchall())
    if len(rows) != len(attachment_ids):
        raise HTTPException(status_code=404, detail="attachment not found")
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
        raise HTTPException(
            status_code=422,
            detail={"error": "page_without_document", "detail": "name the PDF, not its pages"},
        )
    if documents:
        placeholders = ",".join("?" * len(documents))
        cursor = await db.execute(
            "SELECT * FROM attachments WHERE user_uid = ? AND message_id IS NULL"
            f" AND source_id IN ({placeholders}) ORDER BY source_id, page",
            (uid, *documents),
        )
        seen = {row["id"] for row in rows}
        rows.extend(row for row in await cursor.fetchall() if row["id"] not in seen)
    return rows


async def _link_attachments(
    conn: aiosqlite.Connection, uid: str, attachment_ids: list[str], message_id: str
) -> None:
    """Claim the uploads for the user message — same transaction as its
    INSERT, so a failed send leaves them unlinked. The ownership/unlinked
    predicate is re-checked here: the route validated on another connection
    before the availability probe, and a concurrent send from the same user
    could have claimed an id in between. A short rowcount raises
    ``AttachmentUnavailable``; the transaction (the user-message INSERT
    included) rolls back with it."""
    if not attachment_ids:
        return
    placeholders = ",".join("?" * len(attachment_ids))
    cursor = await conn.execute(
        "UPDATE attachments SET message_id = ? WHERE user_uid = ? AND message_id IS NULL"
        f" AND id IN ({placeholders})",
        (message_id, uid, *attachment_ids),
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
) -> dict[str, Any]:
    """One upstream message from a stored row (or the not-yet-stored new
    turn as a mapping). Assistant turns and attachment-free user turns are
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
    text: str = row["content"]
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
            path = attachments.stored_file(data_dir, att["stored_path"])
            if att["kind"] == "image" and estimate_only:
                image_urls.append("")
            elif att["kind"] == "image":
                image_urls.append(await attachments.read_data_url(path, att["mime"]))
            elif estimate_only:
                # The stored per-row count (``ceil(chars / CHARS_PER_TOKEN)``,
                # written at upload) instead of the file: as many filler
                # characters as it stands for, so ``est_prompt_tokens``'s
                # chars // 4 charges exactly that many tokens. The fence and
                # the filename are not reconstructed — a few characters the
                # meter can lose — and a detail GET reads no attachment.
                stored = _row_field(att, "token_estimate") or 0
                text += "x" * (attachments.CHARS_PER_TOKEN * int(stored))
            else:
                text += attachments.inline_text_block(
                    att["filename"], await attachments.read_text(path), preceding=text
                )
        except (OSError, ValueError):
            logger.warning("attachment %s unreadable while building history", att["id"])
            text += f"\n\n[Attached file: {att['filename']} — no longer available]"
    if not image_urls:
        return {"role": row["role"], "content": text, **replay}
    parts: list[dict[str, Any]] = [{"type": "text", "text": text}] if text else []
    parts.extend({"type": "image_url", "image_url": {"url": url}} for url in image_urls)
    return {"role": row["role"], "content": parts, **replay}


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


async def _assemble_history(
    conn: aiosqlite.Connection,
    conversation_id: str,
    data_dir: Path,
    *,
    vision: bool,
    new_turn: Mapping[str, Any] | None = None,
    new_attachment_rows: Iterable[aiosqlite.Row] = (),
    system_prompt: str | None = None,
    resend_reasoning: bool = False,
    summary: tuple[str, str] | None = None,
    until_message_id: str | None = None,
    estimate_only: bool = False,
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
    ``_history_message``)."""
    cursor = await conn.execute(
        "SELECT id, role, content, reasoning FROM messages WHERE conversation_id = ?"
        " ORDER BY created_at, rowid",
        (conversation_id,),
    )
    message_rows = await cursor.fetchall()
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
    for row, attachment_rows in turns:
        history.append(
            await _history_message(
                row,
                attachment_rows,
                data_dir,
                vision=vision,
                resend_reasoning=resend_reasoning,
                estimate_only=estimate_only,
            )
        )
        if not vision:
            omitted += sum(1 for att in attachment_rows if att["kind"] == "image")
        else:
            image_bytes += sum(
                int(att["size"]) for att in attachment_rows if att["kind"] == "image"
            )
    return history, omitted, image_bytes


async def _insert_message(
    conn: aiosqlite.Connection, conversation_id: str, message: dict[str, Any]
) -> None:
    await conn.execute(
        "INSERT INTO messages (id, conversation_id, role, content, reasoning,"
        " reasoning_enabled, reasoning_level, streamed, prompt_tokens,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            message["id"],
            conversation_id,
            message["role"],
            message["content"],
            message["reasoning"],
            int(message["reasoning_enabled"]),
            message["reasoning_level"],
            int(message["streamed"]),
            message.get("prompt_tokens"),
            message["created_at"],
        ),
    )


def _pending_noter(generation: Generation) -> asyncio.Task[None]:
    """M8.14: the wait line for a request that is out but has no first event
    after ``MODEL_PENDING_AFTER_S`` — the model is prefilling or busy with
    other requests, Bungalow's or another client's. Cancelled by the caller
    at the first event (and in its finally)."""

    async def note() -> None:
        await asyncio.sleep(sendgate.MODEL_PENDING_AFTER_S)
        if generation.settling:
            return  # a failure already landed; its rollback is not a wait
        await generation.append({"type": "notice", **sendgate.MODEL_PENDING_NOTICE})

    return asyncio.create_task(note())


async def _admit(
    generation: Generation, weight: int, notices: list[dict[str, str]] | None = None
) -> int:
    """Take ``weight`` from the send gate for this generation, appending
    ``QUEUED_NOTICE`` when the wait passes ``NOTICE_AFTER_S`` (the reader
    sees why nothing is arriving) — to the stream, and to ``notices`` so the
    buffered response carries it too. Returns what is held — the caller's
    to release once the response is open, or in its finally."""
    if weight <= 0:
        return 0

    async def note() -> None:
        await asyncio.sleep(sendgate.NOTICE_AFTER_S)
        if notices is not None:
            notices.append(dict(sendgate.QUEUED_NOTICE))
        await generation.append({"type": "notice", **sendgate.QUEUED_NOTICE})

    noter = asyncio.create_task(note())
    try:
        await sendgate.gate.acquire(weight)
    finally:
        noter.cancel()
    return weight


async def _return_to_draft(
    conn: aiosqlite.Connection,
    conversation_id: str,
    user_message_id: str | None,
    content: str,
) -> None:
    """Take a user message back out of the conversation and hand its text to
    the server-synced draft, in the caller's transaction (committed here).
    The row's DELETE SET NULLs its attachment links (migration 004), which is
    what makes the uploads re-sendable. The draft merge: a send committed
    draft = NULL, so a non-NULL stored draft proves a NEWER concurrent save
    (another device typing mid-flight) — prepend instead of overwriting it,
    the same merge the client applies locally; equal content (a pre-commit
    failure with the autosave still stored) plain-writes, never duplicates;
    empty content (an attachment-only send) leaves the stored draft as it is.
    The unlinked uploads get a fresh ``created_at``: the orphan janitor's 24 h
    count from the upload otherwise — an exchange undone a week later would
    lose its files at the next sweep with the chips still in the composer.
    Shared by the send's rollback and by Undo (M8.2). M8.9: ``user_message_id``
    is None when nothing was persisted — a send cancelled while queued at the
    gate — and only the draft is written."""
    returned: list[str] = []
    if user_message_id is not None:
        cursor = await conn.execute(
            "SELECT id FROM attachments WHERE message_id = ?", (user_message_id,)
        )
        returned = [row["id"] for row in await cursor.fetchall()]
        await conn.execute("DELETE FROM messages WHERE id = ?", (user_message_id,))
    if returned:
        placeholders = ",".join("?" * len(returned))
        await conn.execute(
            f"UPDATE attachments SET created_at = ? WHERE id IN ({placeholders})",
            (_now(), *returned),
        )
    await conn.execute(
        "UPDATE conversations SET draft = CASE"
        " WHEN :content = '' THEN draft"
        " WHEN draft IS NULL OR draft = :content THEN :content"
        " ELSE :content || char(10) || draft END"
        " WHERE id = :id",
        {"content": content, "id": conversation_id},
    )
    await conn.commit()


def _in_flight(conversation_id: str) -> bool:
    generation = hub.get(conversation_id)
    return generation is not None and not generation.done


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
    flip availability or tell the user to start it."""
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
    block, kept turns, replayed traces, images at the fixed estimate and
    text attachments at their stored one — no attachment file is read), and
    ``source`` is ``"estimate"``."""
    config = reasoning.config_from_row(settings_row)
    measured = _measured_prompt_tokens(conversation, message_rows, summary)
    # The would-be payload, reckoned exactly as the send gate reckons it
    # (upstream.prompt_size, M5.2): the measured prefix plus the estimate of
    # the latest reply and anything after it, or the whole-payload estimate.
    payload, _, image_bytes = await _assemble_history(
        conn,
        conversation["id"],
        data_dir,
        vision=bool(settings_row["vision"]),
        system_prompt=conversation["system_prompt"],
        resend_reasoning=config.resend_reasoning,
        summary=summary,
        estimate_only=True,
    )
    added = upstream.prompt_size(payload, measured) - (measured or 0)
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
    }


def _measured_prompt_tokens(
    conversation: aiosqlite.Row | Mapping[str, Any],
    message_rows: Sequence[aiosqlite.Row | Mapping[str, Any]],
    summary: tuple[str, str] | None,
) -> int | None:
    """The latest assistant reply's ``prompt_tokens`` — the engine's own count
    of everything before that reply — or None when there is no usable one:
    no reply, a pre-M4 row, usage never arrived, or a compaction written
    after the reply (the payload shrank; the count describes a payload that
    will not be sent again). Shared by the meter and the send gate,
    which must agree."""
    latest = next((row for row in reversed(message_rows) if row["role"] == "assistant"), None)
    if latest is None or latest["prompt_tokens"] is None:
        return None
    compacted_since = (
        summary is not None
        and conversation["summary_created_at"] is not None
        and _iso(conversation["summary_created_at"]) >= _iso(latest["created_at"])
    )
    return None if compacted_since else int(latest["prompt_tokens"])


def _reserved(settings_row: aiosqlite.Row | Mapping[str, Any]) -> int:
    """What every gate holds back from the window: the one output cap
    plus the clamp margin, so ``min(cap, C − size − margin) == cap`` for
    every admitted payload and the clamp never silently degrades a reply."""
    return int(settings_row["max_output_tokens"]) + upstream.CLAMP_MARGIN_TOKENS


async def _compaction_plan(
    conn: aiosqlite.Connection,
    conversation: aiosqlite.Row,
    settings_row: aiosqlite.Row | Mapping[str, Any],
    message_rows: Sequence[aiosqlite.Row],
    summary: tuple[str, str] | None,
    data_dir: Path,
    *,
    build_request: bool = False,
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
    the detail showed)."""
    config = reasoning.config_from_row(settings_row)
    reserved = _reserved(settings_row)
    context_length = int(settings_row["context_length"])
    room = context_length - reserved
    common: dict[str, Any] = {
        "vision": bool(settings_row["vision"]),
        "system_prompt": conversation["system_prompt"],
        "resend_reasoning": config.resend_reasoning,
        "summary": summary,
        "estimate_only": True,
    }
    whole, _, _ = await _assemble_history(conn, conversation["id"], data_dir, **common)
    measured = _measured_prompt_tokens(conversation, message_rows, summary)
    # "Fits" with a normal next turn's allowance — the same allowance the
    # plan's result ceiling holds back, so the two agree on what "still
    # sends" means (the payload alone fitting is not enough: the send adds
    # the turn).
    fits_now = (
        upstream.prompt_size(whole, measured) + compaction.NEXT_TURN_ALLOWANCE_TOKENS <= room
    )
    has_system = bool(whole) and whole[0]["role"] == "system"
    # The result ceiling's system part is the PROMPT alone: the new summary
    # REPLACES the old block, so counting the old one would understate every
    # recompaction's budget.
    prompt_only = compaction.system_content(conversation["system_prompt"], None)
    system_tokens = (
        upstream.est_prompt_tokens([{"role": "system", "content": prompt_only}])
        if prompt_only is not None
        else 0
    )
    current_cutoff = summary[1] if summary else None
    rungs: list[compaction.Rung] = []
    for kept in compaction.LADDER:
        cutoff_id = compaction.cutoff_for(message_rows, kept, current_cutoff)
        if cutoff_id is None:
            continue
        request_messages, _, _ = await _assemble_history(
            conn,
            conversation["id"],
            data_dir,
            new_turn={"role": "user", "content": compaction.SUMMARY_INSTRUCTION},
            until_message_id=cutoff_id,
            **common,
        )
        # The kept tail as a later send carries it: everything in the
        # would-be payload after the cutoff message.
        offset = 1 if has_system else 0
        position = next(
            i for i, row in enumerate(_kept_rows(message_rows, summary)) if row["id"] == cutoff_id
        )
        tail_tokens = upstream.est_prompt_tokens(whole[offset + position + 1 :])
        rungs.append(
            compaction.Rung(
                kept, cutoff_id, upstream.est_prompt_tokens(request_messages), tail_tokens
            )
        )
    chosen = compaction.plan(
        rungs,
        room=room,
        cap=int(settings_row["max_output_tokens"]),
        margin=upstream.CLAMP_MARGIN_TOKENS,
        context_length=context_length,
        system_tokens=system_tokens,
        fits_now=fits_now,
        has_summary=summary is not None,
    )
    if chosen.cutoff_id is None or not build_request:
        return chosen, None, 0
    # The request that goes upstream is the REAL assembly — attachments read,
    # image data included — sized above by its estimate-only twin, which must
    # never be the list that goes on the wire: it carries filler in place of
    # text attachments and empty image URLs. The task assembles it under the
    # send gate; here only its kwargs and its weight (from the rows).
    request_kwargs: dict[str, Any] = {
        "new_turn": {"role": "user", "content": compaction.SUMMARY_INSTRUCTION},
        "until_message_id": chosen.cutoff_id,
        **common,
        "estimate_only": False,
    }
    _, _, image_bytes = await _assemble_history(
        conn, conversation["id"], data_dir, **{**request_kwargs, "estimate_only": True}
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


async def _sse_frames(generation: Generation) -> AsyncIterator[str]:
    # data: is the payload the client parses; event: mirrors its type for
    # anything speaking native EventSource. json.dumps never emits newlines,
    # so one data: line per frame holds.
    async for event in generation.subscribe():
        yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"


async def owned_conversation(
    conversation_id: str,
    identity: Identity,
    db: aiosqlite.Connection,
) -> aiosqlite.Row:
    """THE shared uid-scoping helper: fetch a conversation row owned by
    ``identity.uid`` or raise ``HTTPException(404)``. Every /conversations/{id}
    route resolves the row through this — never through an unfiltered query."""
    cursor = await db.execute(
        "SELECT * FROM conversations WHERE id = ? AND user_uid = ?",
        (conversation_id, identity.uid),
    )
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    return row


@router.get("/conversations")
async def list_conversations(
    identity: CurrentUser,
    db: DbConnection,
) -> list[dict[str, Any]]:
    """Own conversations, most recently updated first.

    Response: ``[{id, endpoint_id, model, title, system_prompt_name,
    created_at, updated_at}]`` — ``system_prompt_name`` is null without
    a snapshot; the text itself is on the detail only.
    """
    cursor = await db.execute(
        "SELECT * FROM conversations WHERE user_uid = ? ORDER BY updated_at DESC, rowid DESC",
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
    outside the library bounds (``PromptIn``). Title starts as
    ``NEW_CONVERSATION_TITLE``. Response: the conversation as in
    ``list_conversations`` (ids are uuid4 hex; timestamps UTC ISO-8601).
    """
    cursor = await db.execute(
        "SELECT 1 FROM model_settings WHERE endpoint_id = ? AND model = ? AND enabled = 1",
        (body.endpoint_id, body.model),
    )
    if await cursor.fetchone() is None:
        raise HTTPException(status_code=422, detail="model is not enabled on this endpoint")
    now = _now()
    prompt = body.system_prompt
    conversation = {
        "id": uuid4().hex,
        "endpoint_id": body.endpoint_id,
        "model": body.model,
        "title": NEW_CONVERSATION_TITLE,
        "system_prompt_name": prompt.name if prompt is not None else None,
        "created_at": now,
        "updated_at": now,
    }
    await db.execute(
        "INSERT INTO conversations (id, user_uid, endpoint_id, model, title,"
        " system_prompt, system_prompt_name, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            conversation["id"],
            identity.uid,
            conversation["endpoint_id"],
            conversation["model"],
            conversation["title"],
            prompt.body if prompt is not None else None,
            conversation["system_prompt_name"],
            now,
            now,
        ),
    )
    await db.commit()
    return _conversation_out(conversation)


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
    the row is gone — gating the composer's image button. ``reasoning``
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
    kind holds the slot — ``"send"`` or ``"compaction"`` — null when idle.

    Each message carries ``prompt_tokens`` (the engine's count for the
    request that produced an assistant reply; null on user rows, pre-M4
    rows and when usage never arrived); ``context`` is the meter's input
    (``_context_out``: ``{context_length, max_output_tokens,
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
    """
    # The hub is read BEFORE the rows: a generation that finishes between
    # the two must show as finished with its writes visible, never as
    # "not generating" beside a row read from before its commit (a poll that
    # trusts `generating: false` would otherwise miss a fresh summary).
    generation = hub.get(conversation_id)
    in_flight = generation is not None and not generation.done
    conversation = await owned_conversation(conversation_id, identity, db)
    cursor = await db.execute(
        "SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at, rowid",
        (conversation_id,),
    )
    message_rows = await cursor.fetchall()
    linked = await _conversation_attachments(db, conversation_id)
    cursor = await db.execute(
        "SELECT * FROM model_settings WHERE endpoint_id = ? AND model = ?",
        (conversation["endpoint_id"], conversation["model"]),
    )
    settings_row = await cursor.fetchone()
    out = _conversation_out(conversation)
    out["messages"] = [_message_out(row, linked.get(row["id"], ())) for row in message_rows]
    out["vision"] = bool(settings_row["vision"]) if settings_row is not None else False
    out["system_prompt"] = conversation["system_prompt"]
    out["draft"] = conversation["draft"]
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
        )
        out["compact"] = chosen.wire()
    else:
        out["compact"] = None
    out["generating"] = in_flight
    out["generating_kind"] = generation.kind if generation is not None and in_flight else None
    if generation is not None and in_flight:
        out["generating_since"] = generation.started_at.isoformat()
    return out


@router.put("/conversations/{conversation_id}")
async def rename_conversation(
    conversation_id: str,
    body: ConversationRename,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Rename (title only; 422 on empty/whitespace title). Returns the updated
    conversation as in ``list_conversations``."""
    conversation = await owned_conversation(conversation_id, identity, db)
    title = body.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="title must not be empty")
    now = _now()
    await db.execute(
        "UPDATE conversations SET title = ?, updated_at = ? WHERE id = ?",
        (title, now, conversation_id),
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
    draft-only save never wipes them. Debounce is the CLIENT's job — every
    keystroke must not become a request. Returns ``{"draft",
    "composer_prefs"}`` as stored."""
    conversation = await owned_conversation(conversation_id, identity, db)
    draft = body.draft or None
    if body.composer_prefs is not None:
        prefs: dict[str, Any] | None = body.composer_prefs.model_dump()
        await db.execute(
            "UPDATE conversations SET draft = ?, composer_prefs = ? WHERE id = ?",
            (draft, json.dumps(prefs), conversation_id),
        )
    else:
        prefs = _parse_prefs(conversation["composer_prefs"])
        await db.execute(
            "UPDATE conversations SET draft = ? WHERE id = ?", (draft, conversation_id)
        )
    await db.commit()
    return {"draft": draft, "composer_prefs": prefs}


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

    M2 attachment order — collect, delete conversation, delete rows, commit,
    THEN unlink files: the messages cascade SET NULLs ``attachments.
    message_id`` (migration 004 — rollback-to-draft depends on it), so after
    the conversation is gone nothing ties the rows to it and they would read
    as fresh uploads; hence the ids are collected before the DELETE (after
    the wind-down, whose rollback may unlink some — those stay for the
    janitor, as any rolled-back upload does). Files go last and best-effort
    because a file with no row is invisible and harmless (shell cleanup),
    while a row whose file is gone is a 404 the owner can see: an unlink must
    not run ahead of a DELETE that could still roll back.
    """
    await owned_conversation(conversation_id, identity, db)
    await hub.wind_down(conversation_id)
    linked = await _conversation_attachments(db, conversation_id)
    doomed = [row for rows in linked.values() for row in rows]
    await db.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
    if doomed:
        await db.executemany(
            "DELETE FROM attachments WHERE id = ?", [(row["id"],) for row in doomed]
        )
    await db.commit()
    if doomed:
        data_dir = request.app.state.settings.data_dir
        stored_paths = [row["stored_path"] for row in doomed]
        await asyncio.to_thread(attachments.delete_files, data_dir, stored_paths)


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
    conversation = await owned_conversation(conversation_id, identity, db)
    # One definition of the body: the shape lives on the NamedTuple the send
    # gate and the picker read too, so a route cannot drift from it.
    return (await check_availability(request, db, conversation)).wire()


@router.get("/conversations/{conversation_id}/stream")
async def reattach_stream(
    conversation_id: str,
    identity: CurrentUser,
    db: DbConnection,
) -> StreamingResponse:
    """Reattach to the in-flight generation (owner only): SSE replaying every
    buffered event from the start, then following live until ``done``/``error``
    — the cross-device half of the generating indicator, for streaming AND
    non-streaming sends alike (the latter simply yields its terminal event).

    404 JSON when nothing is generating — the client treats that as "already
    done" and refetches the conversation. Closing this response never affects
    the generation; stopping one is the explicit ``POST …/cancel``.
    """
    await owned_conversation(conversation_id, identity, db)
    generation = hub.get(conversation_id)
    if generation is None:
        raise HTTPException(status_code=404, detail="no active generation")
    return StreamingResponse(
        _sse_frames(generation), media_type="text/event-stream", headers=SSE_HEADERS
    )


@router.post("/conversations/{conversation_id}/cancel")
async def cancel_generation(
    conversation_id: str,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Cancel the in-flight generation (owner only, 404 otherwise — a foreign
    live generation is as invisible as its conversation).

    200 ``{"cancelled": true}`` when THIS call aborted it: the task is
    cancelled, the partial discarded, the user message rolled back to
    ``conversations.draft``, and every subscriber gets the distinct
    ``cancelled`` terminal event (not an ``error``) carrying ``{draft}``.
    The DB work happens in the cancelled task, after this response — the
    ``cancelled`` event, appended post-rollback, is the settlement signal.

    409 ``{"error": "nothing_to_cancel"}`` when there is nothing to abort:
    no generation in flight, already finished, the outcome already settling —
    persistence begun (cancel-after-persist is a no-op by contract — a reply
    that has begun landing is never torn back out) or a failure's rollback in
    progress (the ``error`` event still arrives) — or a previous cancel
    already in flight.
    """
    await owned_conversation(conversation_id, identity, db)
    if not hub.cancel(conversation_id):
        raise HTTPException(status_code=409, detail={"error": "nothing_to_cancel"})
    return {"cancelled": True}


class UndoIn(BaseModel):
    """What the client believes the latest exchange is. When given, the
    route refuses (409 ``stale``) if the conversation has moved on — another
    device's send, a refetch that failed — so the dialog the reader confirmed
    always describes what is removed. Headless callers may omit both."""

    user_id: str | None = None
    reply_id: str | None = None


@router.post("/conversations/{conversation_id}/undo")
async def undo_last_exchange(
    conversation_id: str,
    identity: CurrentUser,
    db: DbConnection,
    body: UndoIn | None = None,
) -> dict[str, Any]:
    """M8.2: take the latest exchange back — the last user message and its
    reply, when there is one — and return the message to the composer as the
    server-synced draft, exactly as a cancelled send does (``_return_to_draft``:
    the attachments are unlinked, never deleted, and re-link on the next send;
    the draft merges with a newer one). 200 ``{draft, attachment_ids}``, the
    ids being the returned uploads, for the client to show as chips.

    One level only, and never history editing: the exchange must be the last
    thing in the conversation. 409 ``{"error": "already_generating"}`` while a
    generation or compaction holds the conversation; 422
    ``{"error": "nothing_to_undo"}`` on an empty conversation or when the
    last message is not a user message or a reply to one; 422
    ``{"error": "behind_summary"}`` when the exchange is at or before the
    compaction cutoff (the ladder's lowest rung only) — removing a summarised
    message would make the summary stop applying (its seam FK goes NULL);
    409 ``{"error": "stale"}`` when the body names an exchange that is no
    longer the latest. Owner-scoped like every conversation route (404
    otherwise). Against a concurrent send: the hub's epoch is bumped before
    the rows are read, and a send that passed its own check before that
    refuses to insert (``conversation_changed``) — see ``send_message``. The
    returned ``attachments`` carry the upload's shape (``token_estimate``,
    ``context_length``) so the composer's chips keep their accounting; a
    conversation left empty gets ``NEW_CONVERSATION_TITLE`` back so the next
    send titles it."""
    conversation = await owned_conversation(conversation_id, identity, db)
    if _in_flight(conversation_id):
        raise HTTPException(status_code=409, detail={"error": "already_generating"})
    hub.bump(conversation_id)
    cursor = await db.execute(
        "SELECT id, role, content FROM messages WHERE conversation_id = ?"
        " ORDER BY created_at, rowid",
        (conversation_id,),
    )
    rows = await cursor.fetchall()
    reply: aiosqlite.Row | None = None
    user: aiosqlite.Row | None = None
    if rows and rows[-1]["role"] == "assistant":
        reply = rows[-1]
        if len(rows) >= 2 and rows[-2]["role"] == "user":
            user = rows[-2]
    elif rows and rows[-1]["role"] == "user":
        user = rows[-1]
    if user is None:
        raise HTTPException(status_code=422, detail={"error": "nothing_to_undo"})
    if body is not None and (
        (body.user_id is not None and body.user_id != user["id"])
        or (body.reply_id is not None and (reply is None or body.reply_id != reply["id"]))
        or (body.reply_id is None and body.user_id is not None and reply is not None)
    ):
        raise HTTPException(status_code=409, detail={"error": "stale"})
    active = _active_summary(conversation, rows)
    if active is not None:
        cutoff_index = next(i for i, row in enumerate(rows) if row["id"] == active[1])
        user_index = next(i for i, row in enumerate(rows) if row["id"] == user["id"])
        if cutoff_index >= user_index:
            raise HTTPException(status_code=422, detail={"error": "behind_summary"})
    cursor = await db.execute(
        "SELECT a.id, a.kind, a.filename, a.mime, a.size, a.token_estimate, a.source_id,"
        " a.page FROM attachments a"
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
    if reply is not None:
        await db.execute("DELETE FROM messages WHERE id = ?", (reply["id"],))
    if len(rows) == (2 if reply is not None else 1):
        # Nothing left: the next send is the first message again and must
        # title the conversation, which the success path does only from
        # NEW_CONVERSATION_TITLE.
        await db.execute(
            "UPDATE conversations SET title = ? WHERE id = ?",
            (NEW_CONVERSATION_TITLE, conversation_id),
        )
    await _return_to_draft(db, conversation_id, user["id"], user["content"])
    cursor = await db.execute("SELECT draft FROM conversations WHERE id = ?", (conversation_id,))
    row = await cursor.fetchone()
    logger.info(
        "undo conversation=%s uid=%s reply_removed=%s attachments=%d",
        conversation_id,
        identity.uid,
        reply is not None,
        len(returned),
    )
    # A page rides with its document (M8.6): the ids a re-send names are the
    # top-level ones, and the document's shape carries its pages.
    top_level = [a for a in returned if a["source_id"] is None]
    return {
        "draft": row["draft"] if row is not None else None,
        "attachment_ids": [a["id"] for a in top_level],
        "attachments": [
            {
                **attachments.rows_out([a])[0],
                "token_estimate": a["token_estimate"],
                "context_length": context_length,
                **(
                    {
                        "pages": [
                            {"id": p["id"], "page": p["page"]}
                            for p in returned
                            if p["source_id"] == a["id"]
                        ]
                    }
                    if a["kind"] == "document"
                    else {}
                ),
            }
            for a in top_level
        ],
    }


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
    below.

    ``stream=true`` → ``text/event-stream`` of our event vocabulary
    (``reasoning``/``content`` deltas, then exactly one ``done``, ``error``
    or ``cancelled`` appended only after the DB holds the outcome). Client
    disconnect leaves the generation running; reattach via ``GET …/stream``.

    ``stream=false`` → the task still runs detached (same in-flight state,
    same reattach — a reattaching device sees the deltas live) but the
    response buffers until done: ``{"user_message": {…message fields…},
    "assistant_message": {…, finish_reason}, "notices": [{code, detail}]}``
    — ``finish_reason: "length"`` is the truncation signal for the client's
    footer; ``notices`` (M3, empty when none) is what the send changed
    about the relayed history, today only ``images_omitted`` (below). On
    SSE the same notices arrive as ``notice`` events, each once, before any
    ``reasoning``/``content`` event. The first successful
    send replaces ``NEW_CONVERSATION_TITLE`` with the user message truncated
    to ``TITLE_MAX_CHARS`` — unless a rename landed mid-flight, which wins;
    ``updated_at`` bumps; the stored draft clears.

    Failure contract: 422 on empty/whitespace content without attachments,
    on more than ``MAX_ATTACHMENTS_PER_MESSAGE`` ids, or on an image sent to
    a model whose row lacks ``vision``; 404 when any attachment id is missing,
    another user's or already linked (indistinguishable by design) — all
    before anything persists, the link itself happening in the user
    message's transaction. M3 fit re-check, after the availability probe
    and still before any insert: the history as it will be sent (this turn
    reckoned as the meter does (``upstream.prompt_size``, M5.2: the latest
    reply's measured ``prompt_tokens`` plus the estimate — text by ``chars //
    4``, replayed traces likewise, each image the fixed
    ``IMAGE_TOKEN_ESTIMATE`` — of the reply itself and the new turn; the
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
    per conversation, a compaction included); 409 ``{"error":
    "model_unavailable", reason}`` when the pinned model is DEFINITIVELY
    down (checked before anything persists; M4: an inconclusive probe lets
    the send proceed — the request itself is the better probe). Any
    failure DURING the generation deletes the just-persisted user message and
    writes the content back to ``conversations.draft`` — rollback-to-draft,
    both halves server-side; a draft another device saved mid-flight is
    prepended to, never overwritten. Upstream failures surface as 502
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
    """
    conversation = await owned_conversation(conversation_id, identity, db)
    content = body.content.strip()
    # Duplicates collapse (the same upload listed twice is one attachment);
    # the list's order is not kept — payloads and the upstream history
    # present attachments in upload order.
    attachment_ids = list(dict.fromkeys(body.attachment_ids))
    if not content and not attachment_ids:
        raise HTTPException(status_code=422, detail="content must not be empty")

    if _in_flight(conversation_id):
        raise HTTPException(status_code=409, detail={"error": "already_generating"})
    # M8.2: what the conversation looked like when this send was checked. An
    # Undo landing inside the pre-flight window below (a network round trip)
    # moves it; the task then refuses to insert (see there).
    epoch = hub.epoch(conversation_id)

    # Ownership before the availability probe (a network round trip): a
    # foreign or already-spent id is refused without touching upstream.
    attachment_rows = await _claimable_attachments(db, identity.uid, attachment_ids)
    # The pages a document brought along are linked with it (M8.6).
    attachment_ids = [row["id"] for row in attachment_rows]

    available, reason, endpoint, settings_row = await check_availability(request, db, conversation)
    if available is False or endpoint is None or settings_row is None:
        raise HTTPException(
            status_code=409, detail={"error": "model_unavailable", "reason": reason}
        )
    if not settings_row["vision"] and any(row["kind"] == "image" for row in attachment_rows):
        raise HTTPException(status_code=422, detail="This model can't see images")
    # An attachment-only first message titles from its first (display) filename.
    title_source = content or attachment_rows[0]["filename"]

    endpoint_row = dict(endpoint)
    model_settings = dict(settings_row)
    data_dir = request.app.state.settings.data_dir
    http_client = request.app.state.http
    streamed = body.stream
    # The level the request goes out at: the row's default unless the body
    # names one of the row's levels — anything else is refused, never mapped.
    config = reasoning.config_from_row(settings_row)
    if body.reasoning_level is None:
        reasoning_level = config.default
    elif body.reasoning_level in config.levels:
        reasoning_level = body.reasoning_level
    else:
        raise HTTPException(
            status_code=422,
            detail=f"reasoning_level must be one of: {', '.join(config.levels)}",
        )

    # The history as it will be sent, this turn included — the fit check's
    # input and the task's upstream payload (assembled once; see
    # _assemble_history). Still before any insert.
    cursor = await db.execute(
        "SELECT id, role, prompt_tokens, created_at FROM messages WHERE conversation_id = ?"
        " ORDER BY created_at, rowid",
        (conversation_id,),
    )
    message_rows = await cursor.fetchall()
    summary = _active_summary(conversation, message_rows)
    # M8.9: the pre-flight assembly is the ESTIMATE-ONLY twin — no image is
    # read before the send gate admits the task; the real assembly happens
    # there. Same shape for the fit check (image parts count the same, a text
    # attachment is charged its stored estimate).
    assembly: dict[str, Any] = {
        "vision": bool(settings_row["vision"]),
        "new_turn": {"role": "user", "content": content},
        "new_attachment_rows": attachment_rows,
        "system_prompt": conversation["system_prompt"],
        "resend_reasoning": config.resend_reasoning,
        "summary": summary,
    }
    history_estimate, omitted_images, image_bytes = await _assemble_history(
        db, conversation_id, data_dir, estimate_only=True, **assembly
    )
    weight = sendgate.weight_of(image_bytes)
    # M8.10: heavier than the whole budget is refused here, never admitted
    # "alone" — one conversation could otherwise take the container down
    # while still inside the model's window. Compaction (which sends the
    # images as notes when over budget) or a new chat is the way out.
    max_image_bytes = sendgate.gate.max_image_bytes()
    if image_bytes > max_image_bytes:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "images_over_budget",
                "image_bytes": image_bytes,
                "max_image_bytes": max_image_bytes,
            },
        )
    notices: list[dict[str, str]] = [IMAGES_OMITTED_NOTICE] if omitted_images else []
    # M8.9: the queued notice, when it fires, goes to the stream at once (the
    # wait is when it matters) and to the buffered body through this list —
    # not through ``notices``, whose loop below would emit it a second time.
    late_notices: list[dict[str, str]] = []
    # The meter's reckoning (measured prefix + estimate of the rest)
    # and the meter's reservation (cap + margin) — one number, one line.
    estimate = upstream.prompt_size(
        history_estimate, _measured_prompt_tokens(conversation, message_rows, summary)
    )
    reserved = _reserved(settings_row)
    room = int(settings_row["context_length"]) - reserved
    if estimate > room:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "context_overflow",
                "estimate": estimate,
                "room": room,
                "context_length": int(settings_row["context_length"]),
                "reserved": reserved,
            },
        )

    # Cross-task mailbox: the generation deposits the persisted message
    # payloads (and any internal exception) for the non-streaming response.
    holder: dict[str, Any] = {}

    def _message(
        role: str, text: str, trace: str | None = None, prompt_tokens: int | None = None
    ) -> dict[str, Any]:
        # reasoning_enabled = "a trace was received": deriving it from the
        # level would write false beside a stored trace on an always-on row.
        return {
            "id": uuid4().hex,
            "role": role,
            "content": text,
            "reasoning": trace,
            "reasoning_enabled": bool(trace),
            "reasoning_level": reasoning_level,
            "streamed": streamed,
            # History since M5.2: the wire shape keeps the key (old rows carry
            # it) while the insert no longer writes the column.
            "long_response": False,
            "prompt_tokens": prompt_tokens,
            "created_at": _now(),
            "attachments": [],
        }

    async def generate(generation: Generation) -> None:
        # Own connection: the request-scoped one closes when the HTTP request
        # ends, and this task must outlive any client. Opened INSIDE the try
        # so a cancel landing during connect still yields the terminal event.
        conn: aiosqlite.Connection | None = None
        held = 0
        pending: asyncio.Task[None] | None = None
        try:
            user_message = _message("user", content)
            user_message["attachments"] = attachments.rows_out(attachment_rows)

            async def rollback_to_draft() -> None:
                # The user message vanishes; the content returns as the
                # server-synced draft. Best effort: a dead DB cannot be
                # rolled back either way.
                try:
                    if conn is None:
                        # Cancelled while queued at the gate or during
                        # connect: nothing persisted, but the text still
                        # returns as the draft (M8.9 — the wait can be long).
                        brief = await connect(db_path(data_dir))
                        try:
                            await _return_to_draft(brief, conversation_id, None, content)
                        finally:
                            await brief.close()
                        return
                    await conn.rollback()
                    await _return_to_draft(conn, conversation_id, user_message["id"], content)
                except Exception as cleanup_err:  # noqa: BLE001 — must not mask the outcome
                    logger.warning(
                        "rollback cleanup failed for conversation %s: %s",
                        conversation_id,
                        type(cleanup_err).__name__,
                    )

            async def internal_failure(exc: Exception) -> None:
                # Handled here, not re-raised: the hub would append a second,
                # generic error event. The non-streaming response re-raises
                # from the mailbox instead.
                holder["exception"] = exc
                logger.error(
                    "generation for conversation %s failed: %s",
                    conversation_id,
                    type(exc).__name__,
                )
                await rollback_to_draft()
                await generation.append(
                    {
                        "type": "error",
                        "error": "internal",
                        "status": None,
                        "detail": "generation failed",
                        "draft": content,
                    }
                )

            try:
                # M8.9: admission by the conversation's image bytes, before
                # anything is persisted (a cancel while queued has nothing to
                # roll back) and before any image is read. A wait past
                # NOTICE_AFTER_S tells the reader why the reply is slow.
                # M8.10: released at the first event (see below), or in the
                # finally when the request never opened.
                held = await _admit(generation, weight, late_notices)
                conn = await connect(db_path(data_dir))
                if hub.epoch(conversation_id) != epoch:
                    # An Undo landed between this send's check and here: the
                    # history above was assembled against turns that are gone,
                    # and the commit below would wipe the draft Undo returned.
                    # Nothing persisted; the message goes back to the composer.
                    await generation.append(
                        {
                            "type": "error",
                            "error": "conversation_changed",
                            "status": None,
                            "detail": "the conversation changed while sending",
                            "draft": content,
                        }
                    )
                    return
                cursor = await conn.execute(
                    "SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ?",
                    (conversation_id,),
                )
                row = await cursor.fetchone()
                is_first_message = row is not None and row["n"] == 0
                await _insert_message(conn, conversation_id, user_message)
                await _link_attachments(conn, identity.uid, attachment_ids, user_message["id"])
                # The composer content is a message now; the synced draft clears.
                await conn.execute(
                    "UPDATE conversations SET draft = NULL WHERE id = ?", (conversation_id,)
                )
                await conn.commit()
                holder["user_message"] = user_message

                # What the route changed about the history, before any delta
                # (the client renders it above this turn's reply).
                for notice in notices:
                    await generation.append({"type": "notice", **notice})

                # Always-stream: stream=false is presentation-only, so
                # deltas are appended for reattaching subscribers either way.
                # The REAL assembly (attachments on every turn, stored
                # reasoning stripped unless the row replays it) is built here,
                # under the gate, held until the response is open (below).
                # The user turn is a stored row by now, its uploads linked:
                # the assembly reads it back rather than taking it again.
                history, _, _ = await _assemble_history(
                    conn,
                    conversation_id,
                    data_dir,
                    **{**assembly, "new_turn": None, "new_attachment_rows": ()},
                )
                done_event: dict[str, Any] | None = None
                events = upstream.chat_completion_stream(
                    endpoint_row,
                    model_settings,
                    history,
                    client=http_client,
                    reasoning_level=reasoning_level,
                    size=estimate,
                )
                # M8.10: the generator owns the history now; this frame's
                # reference would otherwise keep every image alive for the
                # whole reply.
                del history
                pending = _pending_noter(generation)
                async for event in events:
                    pending.cancel()
                    if held:
                        # The first event means the response is open: the
                        # body is sent and the encoder has dropped the
                        # images (measured: resident memory is back at idle
                        # within two seconds of the request going out and
                        # stays there for the whole reply), so the weight is
                        # returned here, not when the reply ends.
                        sendgate.gate.release(held)
                        held = 0
                    if event.get("type") == "done":
                        done_event = event
                        break
                    await generation.append(event)
                if done_event is None:
                    raise upstream.UpstreamUnreachable("stream ended without done")

                # Persistence barrier: from here hub.cancel refuses — a reply
                # that has begun landing in the DB is never torn back out.
                generation.begin_persist()
                assistant_message = _message(
                    "assistant",
                    done_event.get("content") or "",
                    done_event.get("reasoning"),
                    done_event.get("prompt_tokens"),
                )
                assistant_message["finish_reason"] = done_event.get("finish_reason") or "stop"
                await _insert_message(conn, conversation_id, assistant_message)
                if is_first_message:
                    # Guarded so a rename that landed mid-generation wins:
                    # only the untouched placeholder gets the auto-title.
                    await conn.execute(
                        "UPDATE conversations SET title = ? WHERE id = ? AND title = ?",
                        (title_source[:TITLE_MAX_CHARS], conversation_id, NEW_CONVERSATION_TITLE),
                    )
                # Title-free bump: the task must never write back the title it
                # saw at send time — a mid-flight rename would be reverted.
                await conn.execute(
                    "UPDATE conversations SET updated_at = ? WHERE id = ?",
                    (_now(), conversation_id),
                )
                await conn.commit()
                holder["assistant_message"] = assistant_message
                # Terminal event only AFTER the commit: "done" tells every
                # subscriber the DB now holds the outcome.
                await generation.append(done_event)
            except asyncio.CancelledError:
                # Settled synchronously at handler entry: from here hub.cancel
                # refuses, so nothing can interrupt the rollback below.
                generation.settle()
                # Flag set = hub cancel (user Cancel, conversation delete, or
                # the shutdown drain — M1.9): roll back, then the distinct
                # terminal event — a cancel is not an error. Unset = cancelled
                # around the hub (loop teardown): re-raise, no DB writes.
                if generation.cancelled:
                    await rollback_to_draft()
                    await generation.append({"type": "cancelled", "draft": content})
                raise
            except (upstream.UpstreamUnreachable, upstream.UpstreamRejected) as err:
                # Settle BEFORE the rollback's awaits: a cancel injected there
                # would escape this handler (CancelledError is not an
                # Exception) and end the stream with no terminal event, the
                # user message stranded and the draft write-back lost.
                generation.settle()
                await rollback_to_draft()
                await generation.append(
                    {"type": "error", **_upstream_failure(err), "draft": content}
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
                if conn is not None and await _conversation_row_gone(conn, conversation_id):
                    logger.info(
                        "generation for conversation %s stopped: conversation deleted mid-send",
                        conversation_id,
                    )
                    await generation.append(
                        {
                            "type": "error",
                            "error": "conversation_gone",
                            "status": None,
                            "detail": "conversation was deleted",
                            "draft": content,
                        }
                    )
                else:
                    await internal_failure(exc)
            except sendgate.OverBudget as err:
                generation.settle()  # same cancel window as the upstream handler
                # M8.10: the route's pre-check passed, then the budget shrank
                # under this send while it waited (an admin raised the upload
                # cap, or the container was resized). Nothing persisted; the
                # same refusal the route gives, as a terminal event.
                logger.info(
                    "generation for conversation %s stopped: images over the send budget",
                    conversation_id,
                )
                await rollback_to_draft()
                await generation.append(
                    {
                        "type": "error",
                        "error": "images_over_budget",
                        "status": None,
                        "detail": "the conversation's images exceed what one send can carry",
                        "image_bytes": err.weight // sendgate.WEIGHT_FACTOR,
                        "max_image_bytes": err.budget // sendgate.WEIGHT_FACTOR,
                        "draft": content,
                    }
                )
            except AttachmentUnavailable:
                generation.settle()  # same cancel window as the upstream handler
                # The route's claim check passed on another connection; a
                # concurrent send (or the janitor) took the id since. A lost
                # race, not a crash: INFO, the usual rollback, its own
                # terminal — the buffered response maps it to the route's 404.
                logger.info(
                    "generation for conversation %s stopped: attachment no longer claimable",
                    conversation_id,
                )
                await rollback_to_draft()
                await generation.append(
                    {
                        "type": "error",
                        "error": "attachment_unavailable",
                        "status": None,
                        "detail": "attachment not found",
                        "draft": content,
                    }
                )
            except Exception as exc:  # noqa: BLE001 — rollback-to-draft covers EVERY failure
                generation.settle()  # same cancel window as the upstream handler
                await internal_failure(exc)
        finally:
            if pending is not None:
                pending.cancel()
            if held:
                sendgate.gate.release(held)
            if conn is not None:
                await conn.close()

    try:
        generation = hub.start(conversation_id, generate)
    except AlreadyGenerating:
        raise HTTPException(status_code=409, detail={"error": "already_generating"}) from None

    if streamed:
        return StreamingResponse(
            _sse_frames(generation), media_type="text/event-stream", headers=SSE_HEADERS
        )

    outcome: dict[str, Any] | None = None
    async for event in generation.subscribe():
        outcome = event
    if outcome is not None and outcome.get("type") == "done" and "assistant_message" in holder:
        return {
            "user_message": holder["user_message"],
            "assistant_message": holder["assistant_message"],
            "notices": notices + late_notices,
        }
    if generation.cancelled or (outcome is not None and outcome.get("type") == "cancelled"):
        # The buffered twin of the "cancelled" event; the flag alone also
        # settles a cancel that landed before any event could be appended.
        return JSONResponse(
            status_code=200,
            content={
                "cancelled": True,
                "draft": (outcome or {}).get("draft", content),
            },
        )
    if outcome is not None and outcome.get("error") == "conversation_gone":
        # The delete race classified in the task: the buffered response says
        # what any other route says about a conversation that no longer
        # exists — a 404, not a 500.
        raise HTTPException(status_code=404, detail="conversation not found")
    if outcome is not None and outcome.get("error") == "conversation_changed":
        # M8.2: an Undo moved the conversation under this send; the message
        # is the caller's again, nothing was persisted.
        return JSONResponse(
            status_code=409,
            content={"error": "conversation_changed", "draft": content},
        )
    if outcome is not None and outcome.get("error") == "attachment_unavailable":
        # The in-task claim re-check lost a race: the same 404 the route's
        # own check answers, not a 500.
        raise HTTPException(status_code=404, detail="attachment not found")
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
            },
        )
    if outcome is not None and outcome.get("error") in (
        "upstream_unreachable",
        "upstream_timeout",
        "upstream_rejected",
    ):
        return JSONResponse(
            status_code=502,
            content={
                "error": outcome["error"],
                "status": outcome.get("status"),
                "code": outcome.get("code"),
                "detail": outcome.get("detail", ""),
                "draft": outcome.get("draft", content),
            },
        )
    exception = holder.get("exception")
    if exception is not None:
        raise exception
    raise HTTPException(status_code=500, detail="generation failed")


@router.post("/conversations/{conversation_id}/compact", status_code=202)
async def compact_conversation(
    conversation_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Compact: summarize the older turns with the pinned model and
    store the summary, so later sends carry the summary block instead of
    those turns (``_assemble_history``). Owner only (404 otherwise); no
    request body. No message row is touched — the transcript stays whole.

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
    "already_generating"}`` while a generation is in flight; then the plan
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
    """
    conversation = await owned_conversation(conversation_id, identity, db)
    if _in_flight(conversation_id):
        raise HTTPException(status_code=409, detail={"error": "already_generating"})
    cursor = await db.execute(
        "SELECT id, role, prompt_tokens, created_at FROM messages WHERE conversation_id = ?"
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
            db, conversation, planned_row, message_rows, summary, data_dir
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

    available, reason, endpoint, settings_row = await check_availability(request, db, conversation)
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
    chosen, request_kwargs, image_bytes = await _compaction_plan(
        db, conversation, settings_row, message_rows, summary, data_dir, build_request=True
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

    weight = sendgate.weight_of(image_bytes)
    if image_bytes > sendgate.gate.max_image_bytes():
        # M8.10: a conversation whose images exceed one send's budget can
        # still be compacted — it is the way out — with its images as notes
        # (the non-vision shape), so the summary is written from the text.
        assert request_kwargs is not None  # build_request=True above
        request_kwargs = {**request_kwargs, "vision": False}
        weight = 0
        logger.warning(
            "compaction of %s sends %d image bytes as notes: over the send budget",
            conversation_id, image_bytes,
        )

    async def compact(generation: Generation) -> None:
        conn: aiosqlite.Connection | None = None
        held = 0
        try:
            try:
                assert request_kwargs is not None  # build_request=True above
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
                if result.get("finish_reason") == "length":
                    raise compaction.TruncatedSummary
                # Persistence barrier: from here hub.cancel refuses, so the
                # write below cannot be torn apart.
                generation.begin_persist()
                created_at = _now()
                cursor = await conn.execute(
                    "UPDATE conversations SET summary = ?, summary_upto_message_id = ?,"
                    " summary_created_at = ? WHERE id = ?",
                    (text, cutoff_id, created_at, conversation_id),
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
                    await generation.append({"type": "cancelled"})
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
        hub.start(conversation_id, compact, kind="compaction")
    except AlreadyGenerating:
        raise HTTPException(status_code=409, detail={"error": "already_generating"}) from None
    return {"ok": True}
