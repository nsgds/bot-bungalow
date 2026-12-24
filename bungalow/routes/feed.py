"""The activity feed and the seen mark (``bungalow.feed`` has the shapes).

``GET /api/projects/activity`` is the snapshot as JSON and ``GET
/api/projects/activity/stream`` the live stream (SSE: the snapshot, then
deltas), both 403 ``project_mode_off`` while Project Mode is off, like the
project routes. The stream resolves who is asking on a connection of its
own that it closes before streaming, so an open feed holds no database
connection. ``PUT /api/conversations/{id}/seen`` is what the open, visible
chat reports: it stamps ``seen_at`` and never ``updated_at`` (seeing a chat
is not interaction); a project chat's is 403 while the mode is off, like
its other routes. Isolation: the feed is keyed on the requester's uid, and
the seen mark resolves the chat through its owner (another user's is 404).
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from bungalow import modes
from bungalow.db import DbConnection, connect, db_path
from bungalow.feed import feed
from bungalow.identity import CurrentUser, resolve_identity
from bungalow.routes.conversations import SSE_HEADERS, usable_conversation

router = APIRouter(prefix="/api")


@router.get("/projects/activity", dependencies=[Depends(modes.require_project_mode)])
async def activity(request: Request, identity: CurrentUser, db: DbConnection) -> dict[str, Any]:
    """The requester's activity snapshot (``type: "snapshot"``)."""
    return await feed.snapshot(db, identity.uid, request.app.state.settings)


@router.get("/projects/activity/stream")
async def activity_stream(request: Request) -> StreamingResponse:
    """The requester's live activity: SSE frames ``event: <type>`` /
    ``data: <json>``, the snapshot first; ``: ping`` comments while quiet.
    Ends at shutdown, after a ``resync`` when it falls behind, and at the
    first ping after Project Mode goes off."""
    settings = request.app.state.settings
    db = await connect(db_path(settings.data_dir))
    try:
        identity = await resolve_identity(request, db)
        if not await modes.project_on(db):
            raise modes.refusal()
    finally:
        await db.close()
    return StreamingResponse(
        feed.stream(identity.uid, settings), media_type="text/event-stream", headers=SSE_HEADERS
    )


@router.put("/conversations/{conversation_id}/seen")
async def mark_seen(
    conversation_id: str, identity: CurrentUser, db: DbConnection
) -> dict[str, str]:
    """``{seen_at}``: the chat is seen as of now, on every device."""
    await usable_conversation(conversation_id, identity, db)
    seen_at = datetime.now(UTC).isoformat()
    await db.execute(
        "UPDATE conversations SET seen_at = ? WHERE id = ? AND user_uid = ?",
        (seen_at, conversation_id, identity.uid),
    )
    await db.commit()
    feed.refresh(identity.uid, chats=[conversation_id])
    return {"seen_at": seen_at}
