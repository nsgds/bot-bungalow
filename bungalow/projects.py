"""The owner-scoped lookups every project route resolves through: the
project, and the file-store entries inside it.

A project groups chats; a project chat is otherwise a Simple chat — its
system message is its own pinned prompt, nothing layered around it.
"""

from typing import Literal

import aiosqlite
from fastapi import HTTPException

from bungalow import codec, filestore, keyring
from bungalow.identity import Identity

# A project's last activity: its own update or its newest chat's, whichever
# is later — over ``projects p LEFT JOIN conversations c ON c.project_id =
# p.id`` grouped by ``p.id``. The project list's order and the admin's
# Project cleanup both read this one expression.
LAST_ACTIVE = "MAX(p.updated_at, COALESCE(MAX(c.updated_at), ''))"


async def owned_project(
    project_id: str, identity: Identity, db: aiosqlite.Connection, *, keyless: bool = False
) -> aiosqlite.Row:
    """THE uid-scoping helper for projects: the row owned by
    ``identity.uid`` or 404 — another user's project is indistinguishable
    from a missing one; an encrypted one is 423 without this browser's
    unlock unless ``keyless`` (the routes a locked project still answers).
    The cursor is closed on the way out, so no read statement outlives the
    lookup (a streaming upload holds its connection for the whole body)."""
    async with db.execute(
        "SELECT * FROM projects WHERE id = ? AND owner_uid = ?", (project_id, identity.uid)
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="project not found")
    if not keyless and codec.is_encrypted(project_id):
        keyring.key_for(project_id)  # locked is 423 whether or not a row needs the key
    return row


_ENTRY_NOT_FOUND = {"folder": "folder not found", "file": "file not found", None: "entry not found"}


async def owned_entry(
    project_id: str,
    entry_id: str,
    identity: Identity,
    db: aiosqlite.Connection,
    kind: Literal["folder", "file"] | None = None,
) -> aiosqlite.Row:
    """The one lookup for a file-store entry: the ``project_entries`` row
    with that id in that project, owned by ``identity.uid`` (and of
    ``kind`` when given), or 404. An id that isn't a store id is the same
    404 before any query."""
    if not filestore.is_id(entry_id):
        raise HTTPException(status_code=404, detail=_ENTRY_NOT_FOUND[kind])
    async with db.execute(
        "SELECT * FROM project_entries WHERE id = ? AND project_id = ? AND owner_uid = ?",
        (entry_id, project_id, identity.uid),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None or (kind is not None and row["kind"] != kind):
        raise HTTPException(status_code=404, detail=_ENTRY_NOT_FOUND[kind])
    return row

