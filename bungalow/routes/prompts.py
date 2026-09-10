"""System-prompt library, the USER surface: presets read-only, own
customs writable.

One ``prompts`` table; ``owner_uid IS NULL`` marks a shared preset, an owned
row is one user's custom. The admin surface for presets (``/api/admin/
prompts``) lives in ``routes.admin`` and writes the same rows; ``PromptIn``
here is also the snapshot shape ``routes.conversations`` accepts at create —
creation copies the text onto the conversation, never a reference, so
nothing here can change what an existing chat sends.

Isolation rule, one shared predicate: every read and write here resolves
its rows by ``owner_uid IS ?`` — NULL for the presets, else the requester's
uid — so another user's custom and a preset are the same 404 on a write
(never 403), and a list holds only presets plus the requester's own rows.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import aiosqlite
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, field_validator

from bungalow.db import DbConnection
from bungalow.identity import CurrentUser

router = APIRouter(prefix="/api")

# Bounds shared with the conversation snapshot (routes.conversations) and
# the preset routes (routes.admin).
NAME_MAX_CHARS = 80
BODY_MAX_CHARS = 32000
# Rows per owner (each user's customs; the presets as one owner). A
# library that keeps growing is one the list route can no longer serve, and
# nothing in-product can prune it once that happens — the create-time cap is
# what keeps it recoverable. The list queries stop at the same number.
PROMPTS_PER_OWNER_MAX = 100


class PromptIn(BaseModel):
    """``{name, body}`` — the library's write shape and the snapshot a
    conversation is created with. Name 1–``NAME_MAX_CHARS`` after strip
    (stored stripped); body 1–``BODY_MAX_CHARS`` verbatim, whitespace kept:
    what a chat displays must be exactly what is sent."""

    name: str
    body: str

    @field_validator("name")
    @classmethod
    def _name_bounds(cls, value: str) -> str:
        value = value.strip()
        if not value or len(value) > NAME_MAX_CHARS:
            raise ValueError(f"name must be 1-{NAME_MAX_CHARS} characters")
        return value

    @field_validator("body")
    @classmethod
    def _body_bounds(cls, value: str) -> str:
        if not value or len(value) > BODY_MAX_CHARS:
            raise ValueError(f"body must be 1-{BODY_MAX_CHARS} characters")
        return value


def _now() -> str:
    return datetime.now(UTC).isoformat()


def prompt_out(row: aiosqlite.Row | dict[str, Any]) -> dict[str, Any]:
    """``PromptOut``: ``{id, name, body, shared, updated_at}``."""
    return {
        "id": row["id"],
        "name": row["name"],
        "body": row["body"],
        "shared": row["owner_uid"] is None,
        "updated_at": row["updated_at"],
    }


async def _list(db: aiosqlite.Connection, owner_uid: str | None) -> list[dict[str, Any]]:
    # ``IS ?`` matches NULL for the presets and equals a uid otherwise — the
    # one predicate behind every read and write here. Same ORDER BY as the
    # admin preset list, so both pages show presets in one order.
    cursor = await db.execute(
        "SELECT id, owner_uid, name, body, updated_at FROM prompts WHERE owner_uid IS ?"
        " ORDER BY name, created_at, id LIMIT ?",
        (owner_uid, PROMPTS_PER_OWNER_MAX),
    )
    return [prompt_out(row) for row in await cursor.fetchall()]


async def _create(
    db: aiosqlite.Connection, owner_uid: str | None, body: PromptIn
) -> dict[str, Any]:
    now = _now()
    row = {
        "id": uuid4().hex,
        "owner_uid": owner_uid,
        "name": body.name,
        "body": body.body,
        "updated_at": now,
    }
    # Count and insert in ONE statement: two requests racing on separate
    # connections cannot both see 99 and land at 101.
    cursor = await db.execute(
        "INSERT INTO prompts (id, owner_uid, name, body, created_at, updated_at)"
        " SELECT ?, ?, ?, ?, ?, ?"
        " WHERE (SELECT COUNT(*) FROM prompts WHERE owner_uid IS ?) < ?",
        (row["id"], owner_uid, body.name, body.body, now, now, owner_uid, PROMPTS_PER_OWNER_MAX),
    )
    if cursor.rowcount != 1:
        raise HTTPException(status_code=422, detail=f"at most {PROMPTS_PER_OWNER_MAX} prompts")
    await db.commit()
    return prompt_out(row)


async def _update(
    db: aiosqlite.Connection, prompt_id: str, owner_uid: str | None, body: PromptIn
) -> dict[str, Any]:
    now = _now()
    cursor = await db.execute(
        "UPDATE prompts SET name = ?, body = ?, updated_at = ?"
        " WHERE id = ? AND owner_uid IS ?",
        (body.name, body.body, now, prompt_id, owner_uid),
    )
    if cursor.rowcount != 1:
        raise HTTPException(status_code=404, detail="prompt not found")
    await db.commit()
    return prompt_out(
        {
            "id": prompt_id,
            "owner_uid": owner_uid,
            "name": body.name,
            "body": body.body,
            "updated_at": now,
        }
    )


async def _delete(db: aiosqlite.Connection, prompt_id: str, owner_uid: str | None) -> None:
    cursor = await db.execute(
        "DELETE FROM prompts WHERE id = ? AND owner_uid IS ?", (prompt_id, owner_uid)
    )
    if cursor.rowcount != 1:
        raise HTTPException(status_code=404, detail="prompt not found")
    await db.commit()


# --- routes: presets read-only, own customs writable ------------------------


@router.get("/prompts")
async def list_prompts(identity: CurrentUser, db: DbConnection) -> dict[str, Any]:
    """``{presets: [PromptOut], mine: [PromptOut]}`` — the shared presets and
    the requester's customs, each sorted by name."""
    return {
        "presets": await _list(db, None),
        "mine": await _list(db, identity.uid),
    }


@router.post("/prompts", status_code=201)
async def create_prompt(
    body: PromptIn, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """Create a custom owned by the requester → 201 ``PromptOut``; 422 outside
    the name/body bounds or at ``PROMPTS_PER_OWNER_MAX`` own rows."""
    return await _create(db, identity.uid, body)


@router.put("/prompts/{prompt_id}")
async def update_prompt(
    prompt_id: str, body: PromptIn, identity: CurrentUser, db: DbConnection
) -> dict[str, Any]:
    """Edit an OWN custom → ``PromptOut``. A preset or another user's row is
    404. Conversations created from the old text keep it (snapshot)."""
    return await _update(db, prompt_id, identity.uid, body)


@router.delete("/prompts/{prompt_id}", status_code=204)
async def delete_prompt(prompt_id: str, identity: CurrentUser, db: DbConnection) -> None:
    """Delete an OWN custom → 204; a preset or another user's row is 404."""
    await _delete(db, prompt_id, identity.uid)

