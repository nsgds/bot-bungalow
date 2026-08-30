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

M1.5: the task ALWAYS streams from the engine (``chat_completion_stream``,
``stream: true`` unconditionally — an endpoint that cannot stream fails
loudly; documented non-goal). The request's ``stream`` flag is
presentation-only: it selects SSE vs the buffered JSON response and is
snapshotted as ``streamed``, nothing more. The no-Stop decision is reversed:
``POST …/cancel`` aborts the in-flight task pre-persistence, rolling back to
draft with a distinct ``cancelled`` terminal event.

M1.9 (audit D1): DELETE winds down any in-flight generation — cancel, then a
bounded wait — before removing the row, because the cancelled task's rollback
writes to the rows being deleted.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

import aiosqlite
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, StrictBool

from bungalow import upstream
from bungalow.db import DbConnection, connect, db_path
from bungalow.identity import CurrentUser, Identity
from bungalow.log import logger
from bungalow.streamhub import AlreadyGenerating, Generation, hub

router = APIRouter(prefix="/api")

# Placeholder title until the first successful send sets the real one.
NEW_CONVERSATION_TITLE = "New conversation"
TITLE_MAX_CHARS = 60

# SSE responses must never be cached or transformed by an intermediary.
SSE_HEADERS = {"Cache-Control": "no-store"}

AvailabilityReason = Literal["endpoint_unreachable", "model_not_listed", "model_disabled"]


class ConversationCreate(BaseModel):
    endpoint_id: str
    model: str


class ConversationRename(BaseModel):
    title: str


class MessageSend(BaseModel):
    content: str
    reasoning: bool = False
    stream: bool = False
    long_response: bool = False


class ComposerPrefs(BaseModel):
    # Exactly the three composer toggles, strict booleans — anything else in
    # the column would be silently wrong forever (it is persisted user state).
    model_config = ConfigDict(extra="forbid")

    reasoning: StrictBool
    streaming: StrictBool
    long_response: StrictBool


class DraftUpdate(BaseModel):
    draft: str | None = None
    composer_prefs: ComposerPrefs | None = None


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _conversation_out(row: aiosqlite.Row | dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "endpoint_id": row["endpoint_id"],
        "model": row["model"],
        "title": row["title"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _message_out(row: aiosqlite.Row | dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "role": row["role"],
        "content": row["content"],
        "reasoning": row["reasoning"],
        "reasoning_enabled": bool(row["reasoning_enabled"]),
        "streamed": bool(row["streamed"]),
        "long_response": bool(row["long_response"]),
        "created_at": row["created_at"],
    }


async def _insert_message(
    conn: aiosqlite.Connection, conversation_id: str, message: dict[str, Any]
) -> None:
    await conn.execute(
        "INSERT INTO messages (id, conversation_id, role, content, reasoning,"
        " reasoning_enabled, streamed, long_response, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            message["id"],
            conversation_id,
            message["role"],
            message["content"],
            message["reasoning"],
            int(message["reasoning_enabled"]),
            int(message["streamed"]),
            int(message["long_response"]),
            message["created_at"],
        ),
    )


def _in_flight(conversation_id: str) -> bool:
    generation = hub.get(conversation_id)
    return generation is not None and not generation.done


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
        cursor = await conn.execute(
            "SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)
        )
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


async def _check_availability(
    request: Request,
    db: aiosqlite.Connection,
    conversation: aiosqlite.Row,
) -> tuple[AvailabilityReason | None, aiosqlite.Row | None, aiosqlite.Row | None]:
    """Observe the pinned model's availability now; returns
    ``(reason, endpoint_row, settings_row)`` with ``reason=None`` when available.
    The settings row is checked first — disabled wins over listed, and a
    disabled model is never probed."""
    cursor = await db.execute(
        "SELECT * FROM model_settings WHERE endpoint_id = ? AND model = ?",
        (conversation["endpoint_id"], conversation["model"]),
    )
    settings_row = await cursor.fetchone()
    if settings_row is None or not settings_row["enabled"]:
        return "model_disabled", None, settings_row
    cursor = await db.execute(
        "SELECT * FROM endpoints WHERE id = ?", (conversation["endpoint_id"],)
    )
    endpoint = await cursor.fetchone()
    try:
        listed = await upstream.list_models(dict(endpoint), client=request.app.state.http)
    except (upstream.UpstreamUnreachable, upstream.UpstreamRejected):
        return "endpoint_unreachable", endpoint, settings_row
    if conversation["model"] not in listed:
        return "model_not_listed", endpoint, settings_row
    return None, endpoint, settings_row


@router.get("/conversations")
async def list_conversations(
    identity: CurrentUser,
    db: DbConnection,
) -> list[dict[str, Any]]:
    """Own conversations, most recently updated first.

    Response: ``[{id, endpoint_id, model, title, created_at, updated_at}]``.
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
    its lifetime, no mid-conversation switching.

    422 if the pair has no ENABLED model_settings row. Title starts as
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
    conversation = {
        "id": uuid4().hex,
        "endpoint_id": body.endpoint_id,
        "model": body.model,
        "title": NEW_CONVERSATION_TITLE,
        "created_at": now,
        "updated_at": now,
    }
    await db.execute(
        "INSERT INTO conversations (id, user_uid, endpoint_id, model, title,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            conversation["id"],
            identity.uid,
            conversation["endpoint_id"],
            conversation["model"],
            conversation["title"],
            now,
            now,
        ),
    )
    await db.commit()
    return _conversation_out(conversation)


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: str,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Conversation metadata plus full message history (owner only, 404 otherwise).

    Response: ``{id, endpoint_id, model, title, created_at, updated_at, draft,
    composer_prefs, generating, generating_since?, messages: [{id, role,
    content, reasoning, reasoning_enabled, streamed, long_response,
    created_at}]}`` with messages in chronological order. ``draft`` is the
    server-synced composer draft (null = none); ``composer_prefs`` the saved
    per-conversation toggle states (null = never saved). ``generating`` is
    live server-side state — true while a generation runs for this
    conversation; it drives the cross-device generating indicator and tells
    the client to reattach (``GET …/stream``). While generating (and ONLY
    then) ``generating_since`` carries the generation start as ISO-8601 UTC —
    the server-anchored elapsed timer; reattaching clients fetch this detail
    first, the SSE vocabulary stays as PLAN states.
    """
    conversation = await owned_conversation(conversation_id, identity, db)
    cursor = await db.execute(
        "SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at, rowid",
        (conversation_id,),
    )
    out = _conversation_out(conversation)
    out["messages"] = [_message_out(row) for row in await cursor.fetchall()]
    out["draft"] = conversation["draft"]
    out["composer_prefs"] = _parse_prefs(conversation["composer_prefs"])
    generation = hub.get(conversation_id)
    in_flight = generation is not None and not generation.done
    out["generating"] = in_flight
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
    composer_prefs?: {reasoning, streaming, long_response}}``; null and ""
    both clear the draft. ``composer_prefs`` (M1.5) is the per-conversation
    toggle memory riding the same debounced autosave — strict booleans, all
    three keys, nothing else (422 otherwise); omitted or null leaves the
    stored prefs untouched, so a draft-only save never wipes them. Debounce is
    the CLIENT's job — every keystroke must not become a request. Returns
    ``{"draft", "composer_prefs"}`` as stored."""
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
    identity: CurrentUser,
    db: DbConnection,
) -> None:
    """Delete a conversation; its messages go with it (FK cascade).

    M1.9 (audit D1): any in-flight generation is wound down FIRST — a hub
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
    """
    await owned_conversation(conversation_id, identity, db)
    await hub.wind_down(conversation_id)
    await db.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
    await db.commit()


@router.get("/conversations/{conversation_id}/availability")
async def conversation_availability(
    conversation_id: str,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Observed availability of the pinned model — checked now, never cached.

    Response: ``{"available": bool, "reason": AvailabilityReason | None}``:
    ``model_disabled`` (settings row missing or not enabled — distinct banner:
    "disabled by an admin"), ``endpoint_unreachable`` (endpoint down),
    ``model_not_listed`` (endpoint up, model absent from /v1/models).
    ``reason`` is None when available.
    """
    conversation = await owned_conversation(conversation_id, identity, db)
    reason, _, _ = await _check_availability(request, db, conversation)
    return {"available": reason is None, "reason": reason}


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


@router.post("/conversations/{conversation_id}/messages", status_code=201)
async def send_message(
    conversation_id: str,
    body: MessageSend,
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> Any:
    """Send: append the user message and relay the FULL history — content
    only, stored reasoning is never resent — to the pinned model, as one
    detached generation task (see module docstring). Body:
    ``{content, reasoning?, stream?, long_response?}`` — the three composer
    toggles (default false) are snapshotted onto both message rows;
    ``reasoning`` selects the request fragment, ``long_response`` the extended
    output cap, and ``stream`` is PRESENTATION-ONLY (M1.5): the engine call
    always streams (``chat_completion_stream``), the flag only picks the
    response shape below.

    ``stream=true`` → ``text/event-stream`` of our event vocabulary
    (``reasoning``/``content`` deltas, then exactly one ``done``, ``error``
    or ``cancelled`` appended only after the DB holds the outcome). Client
    disconnect leaves the generation running; reattach via ``GET …/stream``.

    ``stream=false`` → the task still runs detached (same in-flight state,
    same reattach — a reattaching device sees the deltas live) but the
    response buffers until done: ``{"user_message": {…message fields…},
    "assistant_message": {…, finish_reason}}`` — ``finish_reason: "length"``
    is the truncation signal for the client's footer. The first successful
    send replaces ``NEW_CONVERSATION_TITLE`` with the user message truncated
    to ``TITLE_MAX_CHARS`` — unless a rename landed mid-flight, which wins;
    ``updated_at`` bumps; the stored draft clears.

    Failure contract: 422 on empty/whitespace content; 409
    ``{"error": "already_generating"}`` while a generation is in flight (one
    per conversation); 409 ``{"error": "model_unavailable", reason}``
    when the pinned model is down (checked before anything persists). Any
    failure DURING the generation deletes the just-persisted user message and
    writes the content back to ``conversations.draft`` — rollback-to-draft,
    both halves server-side; a draft another device saved mid-flight is
    prepended to, never overwritten. Upstream failures surface as 502
    ``{"error", "status", "detail", "draft"}`` (non-streaming) or the ``error``
    event (streaming); ``detail`` is generic — upstream bodies are never
    relayed (they can echo the prompt or request headers) — except that a
    timeout is NAMED ("timed out waiting for the model" on
    ``upstream.UpstreamTimeout``), per PLAN's timeout contract (the idle-gap
    source needs a positive ``BUNGALOW_UPSTREAM_TIMEOUT_S`` — 0, the default,
    unbounds generation — while the always-on connect timeout,
    ``upstream.CONNECT_TIMEOUT_S``, can fire at any setting).
    Other failures roll back the same way, then re-raise (500) on the
    non-streaming path — except a conversation deleted mid-send (a DELETE
    landing inside this route's pre-flight window registers no generation for
    the delete's wind-down to cancel; the task's INSERT then hits the FK),
    which surfaces as the ``error: "conversation_gone"`` event (streaming) or
    a 404 (non-streaming), never a 500. A cancel (``POST …/cancel``) rolls
    back the same way and terminates the stream with the ``cancelled`` event;
    the buffered ``stream=false`` response settles as 200
    ``{"cancelled": true, "draft"}``.
    """
    conversation = await owned_conversation(conversation_id, identity, db)
    content = body.content.strip()
    if not content:
        raise HTTPException(status_code=422, detail="content must not be empty")

    if _in_flight(conversation_id):
        raise HTTPException(status_code=409, detail={"error": "already_generating"})

    reason, endpoint, settings_row = await _check_availability(request, db, conversation)
    if reason is not None or endpoint is None or settings_row is None:
        raise HTTPException(
            status_code=409, detail={"error": "model_unavailable", "reason": reason}
        )

    endpoint_row = dict(endpoint)
    model_settings = dict(settings_row)
    data_dir = request.app.state.settings.data_dir
    http_client = request.app.state.http
    reasoning_enabled, streamed, long_response = body.reasoning, body.stream, body.long_response

    # Cross-task mailbox: the generation deposits the persisted message
    # payloads (and any internal exception) for the non-streaming response.
    holder: dict[str, Any] = {}

    def _message(role: str, text: str, reasoning: str | None = None) -> dict[str, Any]:
        return {
            "id": uuid4().hex,
            "role": role,
            "content": text,
            "reasoning": reasoning,
            "reasoning_enabled": reasoning_enabled,
            "streamed": streamed,
            "long_response": long_response,
            "created_at": _now(),
        }

    async def generate(generation: Generation) -> None:
        # Own connection: the request-scoped one closes when the HTTP request
        # ends, and this task must outlive any client. Opened INSIDE the try
        # so a cancel landing during connect still yields the terminal event.
        conn: aiosqlite.Connection | None = None
        try:
            user_message = _message("user", content)

            async def rollback_to_draft() -> None:
                # The user message vanishes; the content returns as the
                # server-synced draft. Best effort: a dead DB cannot be
                # rolled back either way.
                if conn is None:
                    return  # cancelled during connect: nothing persisted
                try:
                    await conn.rollback()
                    await conn.execute(
                        "DELETE FROM messages WHERE id = ?", (user_message["id"],)
                    )
                    # The send committed draft = NULL, so a non-NULL stored
                    # draft proves a NEWER concurrent save (another device
                    # typing mid-flight): prepend instead of overwriting it —
                    # the same merge the client applies locally. Equal content
                    # (a pre-commit failure with the autosave still stored)
                    # plain-writes, never duplicates.
                    await conn.execute(
                        "UPDATE conversations SET draft = CASE"
                        " WHEN draft IS NULL OR draft = :content THEN :content"
                        " ELSE :content || char(10) || draft END"
                        " WHERE id = :id",
                        {"content": content, "id": conversation_id},
                    )
                    await conn.commit()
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
                conn = await connect(db_path(data_dir))
                cursor = await conn.execute(
                    "SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ?",
                    (conversation_id,),
                )
                row = await cursor.fetchone()
                is_first_message = row is not None and row["n"] == 0
                await _insert_message(conn, conversation_id, user_message)
                # The composer content is a message now; the synced draft clears.
                await conn.execute(
                    "UPDATE conversations SET draft = NULL WHERE id = ?", (conversation_id,)
                )
                await conn.commit()
                holder["user_message"] = user_message

                cursor = await conn.execute(
                    "SELECT role, content FROM messages WHERE conversation_id = ?"
                    " ORDER BY created_at, rowid",
                    (conversation_id,),
                )
                # Content only: stored reasoning is NEVER resent upstream.
                history = [
                    {"role": r["role"], "content": r["content"]}
                    for r in await cursor.fetchall()
                ]

                # Always-stream (M1.5): stream=false is presentation-only, so
                # deltas are appended for reattaching subscribers either way.
                done_event: dict[str, Any] | None = None
                events = upstream.chat_completion_stream(
                    endpoint_row,
                    model_settings,
                    history,
                    client=http_client,
                    reasoning_enabled=reasoning_enabled,
                    long_response=long_response,
                )
                async for event in events:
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
                    "assistant", done_event.get("content") or "", done_event.get("reasoning")
                )
                assistant_message["finish_reason"] = done_event.get("finish_reason") or "stop"
                await _insert_message(conn, conversation_id, assistant_message)
                if is_first_message:
                    # Guarded so a rename that landed mid-generation wins:
                    # only the untouched placeholder gets the auto-title.
                    await conn.execute(
                        "UPDATE conversations SET title = ? WHERE id = ? AND title = ?",
                        (content[:TITLE_MAX_CHARS], conversation_id, NEW_CONVERSATION_TITLE),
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
                if isinstance(err, upstream.UpstreamRejected):
                    error, status = "upstream_rejected", err.status
                    detail = f"upstream rejected ({err.status})"
                elif isinstance(err, upstream.UpstreamTimeout):
                    # PLAN: "notice names the timeout" — same error code, so
                    # the client's availability mapping is untouched.
                    error, status = "upstream_unreachable", None
                    detail = "timed out waiting for the model"
                else:
                    error, status = "upstream_unreachable", None
                    detail = "endpoint unreachable"
                await rollback_to_draft()
                await generation.append(
                    {
                        "type": "error",
                        "error": error,
                        "status": status,
                        "detail": detail,
                        "draft": content,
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
                if conn is not None and await _conversation_row_gone(conn, conversation_id):
                    logger.info(
                        "generation for conversation %s stopped: conversation"
                        " deleted mid-send",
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
            except Exception as exc:  # noqa: BLE001 — rollback-to-draft covers EVERY failure
                generation.settle()  # same cancel window as the upstream handler
                await internal_failure(exc)
        finally:
            if conn is not None:
                await conn.close()

    try:
        generation = hub.start(conversation_id, generate)
    except AlreadyGenerating:
        raise HTTPException(
            status_code=409, detail={"error": "already_generating"}
        ) from None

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
    if outcome is not None and outcome.get("error") in ("upstream_unreachable", "upstream_rejected"):
        return JSONResponse(
            status_code=502,
            content={
                "error": outcome["error"],
                "status": outcome.get("status"),
                "detail": outcome.get("detail", ""),
                "draft": outcome.get("draft", content),
            },
        )
    exception = holder.get("exception")
    if exception is not None:
        raise exception
    raise HTTPException(status_code=500, detail="generation failed")
