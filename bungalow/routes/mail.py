"""Mail between a project's chats, as its owner sees it: the project's
recent notes and where its next clicks are, a piece whole (the wire clips
its text elsewhere), Don't send for a note still waiting, and Dismiss for a
request waiting to be answered; and the automatic replies' controls — the
project-wide Stop and Resume, and a paused run of replies' Allow ("Let them
continue"), Resume and hide ("Leave paused").

Isolation rule: the project resolves through ``projects.owned_project`` and
a piece or a chain through its ``owner_uid``; another user's is the same 404
as a missing one. While Project Mode is off every route here is 403
``project_mode_off`` (``modes.require_project_mode``), like the project
routes. Nothing here generates, and none of it is interaction: they stamp
no chat. A change that may start automatic work wakes the scheduler, and
the owner's activity feed hears of it. Every state change is one guarded
UPDATE whose row count is the answer. Logs carry ids only.
"""

from datetime import UTC, datetime
from typing import Any, Literal

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request

from bungalow import codec, keyring, limits, mail, modes, projects
from bungalow.db import DbConnection
from bungalow.feed import feed
from bungalow.identity import CurrentUser
from bungalow.log import logger
from bungalow.routes.conversations import answering_out

router = APIRouter(prefix="/api", dependencies=[Depends(modes.require_project_mode)])


@router.get("/projects/{project_id}/mail")
async def project_mail(
    project_id: str, view: Literal["recent", "waiting"], identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """``view=recent``: ``{view, mail: [piece]}`` — the project's notes that
    were sent, newest first, at most ``mail.RECENT_LIMIT``. ``view=waiting``:
    ``{view, questions, answers, answering}`` (``mail.project_waiting``) —
    the requests waiting in their chats (``to``) for the user to answer,
    any hold; the answers and notices waiting in the chats that asked for
    their next message; and the requests a chat took up that wait on other
    chats, ``[{request, closing, open}]`` (what has arrived for each, and
    its sub-requests still open), each list oldest first. Pieces are in the
    wire shape (``mail.wire``: text clipped, ``text_chars`` its length)."""
    await projects.owned_project(project_id, identity, db)
    if view == "recent":
        pieces = await mail.recent(db, project_id, identity.uid)
        return {"view": view, "mail": [mail.wire(piece) for piece in pieces]}
    found = await mail.project_waiting(db, project_id, identity.uid)
    return {
        "view": view,
        "questions": [mail.wire(piece) for piece in found.questions],
        "answers": [mail.wire(piece) for piece in found.answers],
        "answering": [answering_out(entry) for entry in found.answering],
    }


@router.get("/mail/{mail_id}")
async def get_mail(mail_id: str, identity: CurrentUser, db: DbConnection) -> dict[str, Any]:
    """One piece in the wire shape with its text whole (Show all); 404 when
    there is no such piece of the caller's."""
    piece = await mail.owned(db, mail_id, identity.uid) or await mail.owned_copy(
        db, mail_id, identity.uid
    )
    if piece is None:
        raise HTTPException(status_code=404, detail="mail not found")
    return mail.wire(piece, clip=mail.TEXT_MAX_CHARS)


@router.post("/mail/{mail_id}/dismiss")
async def dismiss_mail(
    mail_id: str, request: Request, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """Don't send: a note, answer or notice waiting for its chat's next
    turn is ``dismissed`` and never carried (a dismissed answer counts as
    seen: the question it closes may be answered without it). Dismiss: a
    request waiting to be answered (any hold) is ``dismissed`` — it stays in
    view, marked — and its asker gets the notice that no answer will come,
    in the same commit (``mail.dismiss``: one guarded UPDATE). → the piece;
    404 when there is no such piece of the caller's; 409 ``not_waiting``
    with its ``state`` when it no longer waits (carried, answered, withdrawn
    or dismissed already)."""
    done, piece = await mail.dismiss(db, mail_id, identity.uid)
    if piece is None:
        raise HTTPException(status_code=404, detail="mail not found")
    if not done:
        raise HTTPException(
            status_code=409, detail={"error": "not_waiting", "state": piece.state}
        )
    await db.commit()
    logger.info(
        "mail %s dismissed uid=%s number=%d kind=%s",
        piece.id,
        identity.uid,
        piece.number,
        piece.kind,
    )
    # A dismissed request's notice may start its asker's re-run.
    request.app.state.scheduler.wake()
    feed.refresh_project(identity.uid, piece.project_id)
    return mail.wire(piece)


# --- automatic replies -------------------------------------------------------------


def _now() -> str:
    return datetime.now(UTC).isoformat()


def chain_out(row: aiosqlite.Row, caps: dict[str, int]) -> dict[str, Any]:
    """A run of automatic replies (a chain) as the feed's ``paused`` lists
    it: ``{chain, reason, first_words, used, budget, changes,
    changes_allowed, seconds, hidden, more}`` — ``reason`` its pause, null
    once it runs again; ``more`` what Allow would add (``caps``: the limits
    in force), null unless paused at a limit."""
    return {
        "chain": row["id"],
        "reason": row["paused"],
        "first_words": row["first_words"],
        "used": row["used"],
        "budget": row["budget"],
        "changes": row["changes"],
        "changes_allowed": row["changes_allowed"],
        "seconds": row["seconds"],
        "hidden": row["banner_hidden_at"] is not None,
        "more": mail.allowed_more(row["paused"], caps),
    }


_CHAIN_COLUMNS = (
    "id, paused, first_words, used, budget, changes, changes_allowed, seconds, banner_hidden_at"
)


async def _changed_chain(
    db: aiosqlite.Connection,
    project_id: str,
    chain_id: str,
    uid: str,
    sql: str,
    params: tuple[Any, ...],
) -> aiosqlite.Row:
    """Run one guarded UPDATE of the owner's chain in the project (``sql``
    sets and conditions; ``WHERE`` scoping added here): the chain as it
    stands after, or 404 when there is no such chain, or 409 ``not_paused``
    with its ``paused`` when the guard didn't hold."""
    cursor = await db.execute(
        f"{sql} AND id = ? AND project_id = ? AND owner_uid = ? RETURNING {_CHAIN_COLUMNS}",
        (*params, chain_id, project_id, uid),
    )
    row = await cursor.fetchone()
    if row is not None:
        return row
    cursor = await db.execute(
        f"SELECT {_CHAIN_COLUMNS} FROM mail_chains WHERE id = ? AND project_id = ?"
        " AND owner_uid = ?",
        (chain_id, project_id, uid),
    )
    found = await cursor.fetchone()
    if found is None:
        raise HTTPException(status_code=404, detail="not found")
    raise HTTPException(status_code=409, detail={"error": "not_paused", "paused": found["paused"]})


def _arm(project_id: str, chain_ids: list[str]) -> None:
    if codec.is_encrypted(project_id):
        for chain_id in chain_ids:
            keyring.arm_chain(chain_id, project_id)


def _started(request: Request, uid: str, project_id: str) -> None:
    request.app.state.scheduler.wake()
    feed.refresh_project(uid, project_id)


@router.post("/projects/{project_id}/automatic/stop")
async def stop_automatic(
    project_id: str, request: Request, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """The project-wide Stop: its automatic replies pause
    (``projects.auto_paused`` ``stopped``, stored), and the one running is
    stopped — it gives up on its question as a chat's Stop does (the answer
    discarded, its file changes put back, the question held for a hand
    answer and its asker told at once); what waits stays until Resume. The
    person's own messages are untouched. → ``{auto_paused: "stopped",
    stopped: [generation ids]}``. Idempotent."""
    await projects.owned_project(project_id, identity, db)
    await db.execute(
        "UPDATE projects SET auto_paused = 'stopped' WHERE id = ? AND owner_uid = ?",
        (project_id, identity.uid),
    )
    await db.commit()
    stopped = request.app.state.scheduler.stop_project(project_id)
    feed.refresh_project(identity.uid, project_id)
    logger.info(
        "automatic replies stopped project=%s uid=%s running=%d",
        project_id,
        identity.uid,
        len(stopped),
    )
    return {"auto_paused": "stopped", "stopped": stopped}


@router.post("/projects/{project_id}/automatic/resume")
async def resume_automatic(
    project_id: str, request: Request, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """Resume the project's automatic replies: the project-wide Stop lifted,
    and every run of replies paused by it, by a restart, by Project Mode off
    or by an encrypted project's key leaving the server going again — with
    the budgets it had (one paused at its limits needs its own Allow). →
    ``{auto_paused: null, resumed: [chain ids]}``."""
    await projects.owned_project(project_id, identity, db)
    await db.execute(
        "UPDATE projects SET auto_paused = NULL WHERE id = ? AND owner_uid = ?",
        (project_id, identity.uid),
    )
    cursor = await db.execute(
        "UPDATE mail_chains SET paused = NULL, banner_hidden_at = NULL WHERE project_id = ?"
        f" AND owner_uid = ? AND paused IN {mail.RESUMABLE!r} RETURNING id",
        (project_id, identity.uid),
    )
    resumed = [row["id"] for row in await cursor.fetchall()]
    await db.commit()
    # A project's Stop pauses no chain, but every key went with it.
    waiting = await mail.chains_waiting(db, project_id=project_id)
    _arm(project_id, sorted({*resumed, *waiting}))
    _started(request, identity.uid, project_id)
    logger.info(
        "automatic replies resumed project=%s uid=%s chains=%d",
        project_id,
        identity.uid,
        len(resumed),
    )
    return {"auto_paused": None, "resumed": resumed}


@router.post("/projects/{project_id}/chains/{chain_id}/allow")
async def allow_chain(
    project_id: str, chain_id: str, request: Request, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """"Let them continue": a run of replies paused at its limit goes on —
    paused for its replies (``budget``), as many more as the admin's limit
    gives (``hop_budget``); paused for its shared file changes
    (``changes``), as many more changes as one reply may make
    (``max_file_changes``). → the chain (``chain_out``); 409 ``not_paused``
    when it isn't paused at a limit."""
    await projects.owned_project(project_id, identity, db)
    caps = await limits.in_force(db, request.app.state.settings)
    cursor = await db.execute(
        "SELECT paused FROM mail_chains WHERE id = ? AND project_id = ? AND owner_uid = ?",
        (chain_id, project_id, identity.uid),
    )
    found = await cursor.fetchone()
    if found is not None and found["paused"] == "changes":
        sql = (
            "UPDATE mail_chains SET changes_allowed = changes_allowed + ?, paused = NULL,"
            " banner_hidden_at = NULL WHERE paused = 'changes'"
        )
        more = caps["max_file_changes"]
    else:
        sql = (
            "UPDATE mail_chains SET budget = budget + ?, paused = NULL, banner_hidden_at = NULL"
            " WHERE paused = 'budget'"
        )
        more = caps["hop_budget"]
    row = await _changed_chain(db, project_id, chain_id, identity.uid, sql, (more,))
    await db.commit()
    _arm(project_id, [chain_id])
    _started(request, identity.uid, project_id)
    logger.info(
        "automatic replies allowed chain=%s uid=%s more=%d", chain_id, identity.uid, more
    )
    return chain_out(row, caps)


@router.post("/projects/{project_id}/chains/{chain_id}/resume")
async def resume_chain(
    project_id: str, chain_id: str, request: Request, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """Resume one run of replies paused by a restart, Project Mode off or a
    Stop, with the budgets it had. → the chain; 409 ``not_paused`` when it
    isn't paused so (one paused at its limits needs Allow)."""
    await projects.owned_project(project_id, identity, db)
    row = await _changed_chain(
        db,
        project_id,
        chain_id,
        identity.uid,
        "UPDATE mail_chains SET paused = NULL, banner_hidden_at = NULL"
        f" WHERE paused IN {mail.RESUMABLE!r}",
        (),
    )
    await db.commit()
    _arm(project_id, [chain_id])
    _started(request, identity.uid, project_id)
    return chain_out(row, {})


@router.post("/projects/{project_id}/chains/{chain_id}/hide")
async def hide_chain(
    project_id: str, chain_id: str, request: Request, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """"Leave paused": the paused run's banner is hidden, on every device;
    it stays paused, and Allow or Resume still takes it on. → the chain;
    409 ``not_paused`` when it runs."""
    await projects.owned_project(project_id, identity, db)
    row = await _changed_chain(
        db,
        project_id,
        chain_id,
        identity.uid,
        "UPDATE mail_chains SET banner_hidden_at = ? WHERE paused IS NOT NULL",
        (_now(),),
    )
    await db.commit()
    feed.refresh_project(identity.uid, project_id)
    caps = await limits.in_force(db, request.app.state.settings)
    return chain_out(row, caps)
