"""Projects: CRUD, the project's chats, and the Files tab's seen mark.

Isolation rule: every route resolves the project through
``projects.owned_project`` (another user's project is the same 404 as a
missing one). Creating a project needs ``may_create_projects`` (the
``BUNGALOW_PROJECTS_GROUP`` gate, empty = everyone); an owner keeps reading,
chatting in and deleting their projects without it. While Project Mode is
off every route here is 403 ``project_mode_off``, checked right after
identity (``modes.require_project_mode``).
"""

import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, field_validator

from bungalow import deletion, filestore, mail, modes, projects
from bungalow.db import DbConnection
from bungalow.feed import feed
from bungalow.identity import CurrentUser
from bungalow.log import logger
from bungalow.routes.conversations import _conversation_out
from bungalow.streamhub import hub

router = APIRouter(prefix="/api", dependencies=[Depends(modes.require_project_mode)])

NAME_MAX_CHARS = 80
# Projects per owner; the list route stops at the same number.
PROJECTS_PER_OWNER_MAX = 100


def _now() -> str:
    return datetime.now(UTC).isoformat()


class ProjectName(BaseModel):
    name: str

    @field_validator("name")
    @classmethod
    def _name_bounds(cls, value: str) -> str:
        value = value.strip()
        if not value or len(value) > NAME_MAX_CHARS:
            raise ValueError(f"name must be 1-{NAME_MAX_CHARS} characters")
        return value


class FilesSeen(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seen_upto: str | None = None

    @field_validator("seen_upto")
    @classmethod
    def _stamp(cls, value: str | None) -> str | None:
        return None if value is None else filestore.iso_stamp(value)


def _project_out(row: aiosqlite.Row, marked: dict[str, int]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_active": row["last_active"],
        "chat_count": row["chat_count"],
        "files_changed_unseen": marked.get(row["id"], 0),
    }


# The list and detail columns.
_PROJECT_COLUMNS = f"p.*, COUNT(c.id) AS chat_count, {projects.LAST_ACTIVE} AS last_active"


async def _one_project_out(db: aiosqlite.Connection, project_id: str) -> dict[str, Any]:
    cursor = await db.execute(
        f"SELECT {_PROJECT_COLUMNS} FROM projects p"
        " LEFT JOIN conversations c ON c.project_id = p.id WHERE p.id = ? GROUP BY p.id",
        (project_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="project not found")
    return _project_out(
        row, await filestore.changed_unseen_counts(db, row["owner_uid"], project_id)
    )


@router.get("/projects")
async def list_projects(identity: CurrentUser, db: DbConnection) -> list[dict[str, Any]]:
    """Own projects, most recently active first: ``[{id, name, created_at,
    updated_at, last_active, chat_count, files_changed_unseen}]`` — the
    last the files marked in its Files tab (``filestore.changed_unseen``)."""
    cursor = await db.execute(
        f"SELECT {_PROJECT_COLUMNS} FROM projects p"
        " LEFT JOIN conversations c ON c.project_id = p.id"
        " WHERE p.owner_uid = ? GROUP BY p.id ORDER BY last_active DESC, p.rowid DESC LIMIT ?",
        (identity.uid, PROJECTS_PER_OWNER_MAX),
    )
    rows = await cursor.fetchall()
    marked = await filestore.changed_unseen_counts(db, identity.uid)
    return [_project_out(row, marked) for row in rows]


@router.post("/projects", status_code=201)
async def create_project(
    body: ProjectName, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """``{name}`` (1–``NAME_MAX_CHARS`` after strip) → 201, the list shape.
    403 ``{error: "projects_not_allowed"}`` outside ``BUNGALOW_PROJECTS_GROUP``;
    422 at ``PROJECTS_PER_OWNER_MAX`` (counted and inserted in one statement)."""
    if not identity.may_create_projects:
        raise HTTPException(status_code=403, detail={"error": "projects_not_allowed"})
    project_id = uuid4().hex
    now = _now()
    cursor = await db.execute(
        "INSERT INTO projects (id, owner_uid, name, created_at, updated_at)"
        " SELECT ?, ?, ?, ?, ? WHERE (SELECT COUNT(*) FROM projects WHERE owner_uid = ?) < ?",
        (project_id, identity.uid, body.name, now, now, identity.uid, PROJECTS_PER_OWNER_MAX),
    )
    if cursor.rowcount == 0:
        raise HTTPException(
            status_code=422, detail=f"at most {PROJECTS_PER_OWNER_MAX} projects per user"
        )
    await db.commit()
    return await _one_project_out(db, project_id)


@router.get("/projects/{project_id}")
async def get_project(project_id: str, identity: CurrentUser, db: DbConnection) -> dict[str, Any]:
    """The project in the list shape."""
    await projects.owned_project(project_id, identity, db)
    return await _one_project_out(db, project_id)


@router.put("/projects/{project_id}")
async def rename_project(
    project_id: str, body: ProjectName, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """``{name}`` → the list shape."""
    await projects.owned_project(project_id, identity, db)
    await db.execute(
        "UPDATE projects SET name = ?, updated_at = ? WHERE id = ?",
        (body.name, _now(), project_id),
    )
    await db.commit()
    return await _one_project_out(db, project_id)


@router.put("/projects/{project_id}/files-seen")
async def files_seen(
    project_id: str, body: FilesSeen, identity: CurrentUser, db: DbConnection
) -> dict[str, str | None]:
    """``{seen_upto?}`` → ``{files_seen_at, previous}``: the shown Files tab
    says the person looked, which clears its marks on every device (the
    feed's ``files`` event). ``seen_upto`` is the visit's listing's, so a
    write committed after that read stays marked (null: nothing to clear);
    absent, the time now. ``previous`` is the stamp before (null: never
    looked), the ``since`` of the visit's later listings. Never moves
    backwards, and never ``updated_at``: looking is not activity. 503
    ``{error: busy}`` when the store's write lock can't be had."""
    await projects.owned_project(project_id, identity, db)
    now = datetime.now(UTC).isoformat(timespec="microseconds")
    if "seen_upto" not in body.model_fields_set:
        upto: str | None = now
    else:
        upto = None if body.seen_upto is None else min(body.seen_upto, now)
    try:
        await db.execute("BEGIN IMMEDIATE")
    except aiosqlite.OperationalError:
        raise HTTPException(status_code=503, detail={"error": "busy"}) from None
    try:
        async with db.execute(
            "SELECT files_seen_at FROM projects WHERE id = ? AND owner_uid = ?",
            (project_id, identity.uid),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="project not found")
        previous = seen_at = row[0]
        if upto is not None:
            async with db.execute(
                "UPDATE projects SET files_seen_at = MAX(COALESCE(files_seen_at, ''), ?)"
                " WHERE id = ? RETURNING files_seen_at",
                (upto, project_id),
            ) as cursor:
                seen_at = (await cursor.fetchall())[0][0]
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    feed.files_changed(identity.uid, project_id)
    return {"files_seen_at": seen_at, "previous": previous}


@router.delete("/projects/{project_id}", status_code=204)
async def delete_project(
    project_id: str, request: Request, identity: CurrentUser, db: DbConnection
) -> None:
    """Delete a project with all its chats and files, immediately — the chat
    delete's order for many chats: the scheduler closes the project (no
    automatic reply starts in it; one in its pre-flight stops), every
    chat's generation is wound down CONCURRENTLY (one overall bound, not
    ``WIND_DOWN_TIMEOUT_S`` each in turn), then
    ``deletion.delete_project_rows`` in one transaction (the
    doomed attachment rows collected and deleted first, the project with
    everything that cascades from it, the blobs nothing references any more
    released); the commit — the owner's activity feed then hears the
    project and its chats went, its pauses and held questions with them —
    and only then the attachment files and the blobs unlinked."""
    await projects.owned_project(project_id, identity, db)
    cursor = await db.execute("SELECT id FROM conversations WHERE project_id = ?", (project_id,))
    chat_ids = [row["id"] for row in await cursor.fetchall()]
    scheduler = request.app.state.scheduler
    # Nothing automatic starts in it from now; forgotten once it is gone.
    scheduler.close(project_id, *chat_ids)
    try:
        for chat_id in chat_ids:
            hub.stop_preflights(chat_id, automatic_only=True, reason="delete")
        await asyncio.gather(*(hub.wind_down(chat_id) for chat_id in chat_ids))
        # The write lock before the delete's existence check and its look at
        # what references the project's versions.
        await db.execute("BEGIN IMMEDIATE")
        try:
            deleted = await deletion.delete_project_rows(db, identity.uid, project_id)
        except BaseException:
            await db.rollback()
            raise
        await db.commit()
        feed.project_gone(identity.uid, project_id, chat_ids)
        logger.info(
            "project %s deleted uid=%s chats=%d attachments=%d entries=%d blobs=%d",
            project_id,
            identity.uid,
            deleted.chats,
            deleted.attachments,
            deleted.entries,
            len(deleted.blobs),
        )
        await asyncio.to_thread(
            deletion.unlink_deleted, request.app.state.settings.data_dir, deleted
        )
    finally:
        scheduler.forget(project_id, *chat_ids)


@router.get("/projects/{project_id}/delete-summary")
async def project_delete_summary(
    project_id: str, identity: CurrentUser, db: DbConnection
) -> dict[str, int]:
    """What deleting the project removes, for its confirm: ``{chats, files,
    folders, versions, bytes_freed}`` — visible versions, and the distinct
    stored bytes no version outside the project uses."""
    await projects.owned_project(project_id, identity, db)
    return await filestore.project_summary(db, project_id, identity.uid)


@router.get("/projects/{project_id}/conversations")
async def list_project_conversations(
    project_id: str, identity: CurrentUser, db: DbConnection
) -> list[dict[str, Any]]:
    """The project's chats, most recently updated first, in the
    ``GET /api/conversations`` shape plus what waits in each as the list is
    read (``mail.waiting_counts``): ``waiting_requests``, the requests
    waiting there for the user to answer, and ``waiting_answers``, the
    answers and notices waiting for its next message plus each question it
    took up that waits on nothing now (whose arrived answers count with it,
    once)."""
    await projects.owned_project(project_id, identity, db)
    cursor = await db.execute(
        "SELECT * FROM conversations WHERE project_id = ? AND user_uid = ?"
        " ORDER BY updated_at DESC, rowid DESC",
        (project_id, identity.uid),
    )
    rows = await cursor.fetchall()
    counts = await mail.waiting_counts(db, project_id, identity.uid)
    none = {"requests": 0, "answers": 0}
    return [
        {
            **_conversation_out(row),
            "waiting_requests": counts.get(row["id"], none)["requests"],
            "waiting_answers": counts.get(row["id"], none)["answers"],
        }
        for row in rows
    ]
