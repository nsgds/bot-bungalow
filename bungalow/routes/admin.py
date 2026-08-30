"""Admin API: endpoints CRUD, model discovery merge, model_settings upsert.

Admins manage endpoints and model settings ONLY — no route here (or anywhere)
reads another user's conversations. All routes gate on ``AdminUser`` (403).
The admin panel UI is M3; this module is API only. Reasoning request fragments
(M1) live on endpoints (default ``'{}'`` — inert) with nullable per-model
overrides (NULL = inherit the endpoint value).
"""

import json
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

import aiosqlite
import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from bungalow.db import DbConnection
from bungalow.identity import AdminUser
from bungalow.upstream import UpstreamRejected, UpstreamUnreachable, list_models

router = APIRouter(prefix="/api/admin")

ModelStatus = Literal["new", "ok", "not_listed"]


def _validate_fragment(value: str | None) -> str | None:
    """A fragment must be a string containing a JSON *object* — arrays and
    scalars merge into nothing sensible. Rejecting at write time keeps
    resolve_fragments' bad-config degradation a belt, not the interface."""
    if value is None:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        # ValueError, not TRY004's TypeError: pydantic maps only ValueError to 422.
        raise ValueError("must be a JSON object")  # noqa: TRY004
    return value


class EndpointCreate(BaseModel):
    name: str
    base_url: str  # without the /v1 suffix
    api_key: str | None = None
    output_cap_param: str = "max_tokens"
    send_include_usage: bool = True
    # '{}' = inert toggle; strict endpoints reject unrecognized arguments.
    reasoning_on_json: str = "{}"
    reasoning_off_json: str = "{}"

    @field_validator("base_url")
    @classmethod
    def _base_url_parseable(cls, value: str) -> str:
        # Defense in depth: upstream.py degrades an unparseable stored URL to
        # UpstreamUnreachable, but rejecting it at write time is kinder.
        try:
            httpx.URL(value)
        except httpx.InvalidURL as exc:
            raise ValueError(f"unparseable base_url: {exc}") from exc
        return value

    @field_validator("reasoning_on_json", "reasoning_off_json")
    @classmethod
    def _fragment_is_json_object(cls, value: str) -> str:
        result = _validate_fragment(value)
        assert result is not None  # non-nullable field
        return result


class EndpointUpdate(EndpointCreate):
    """PUT semantics: replace the mutable fields. ``api_key=None`` keeps the
    stored key (so updates never require re-entering it); ``api_key=""`` clears it."""


class ModelSettingsUpsert(BaseModel):
    """context_length is mandatory — the standard /v1/models schema carries no
    metadata, so the admin asserts it. It is a claim, not a tested fact."""

    enabled: bool = False
    context_length: int = Field(gt=0)
    vision: bool = False
    max_output_tokens: int = Field(default=4096, gt=0)
    extended_max_output_tokens: int = Field(default=16384, gt=0)
    display_name: str | None = None
    # NULL = inherit the endpoint fragment; '' is invalid JSON, not inherit.
    reasoning_on_json: str | None = None
    reasoning_off_json: str | None = None

    @field_validator("reasoning_on_json", "reasoning_off_json")
    @classmethod
    def _fragment_is_json_object(cls, value: str | None) -> str | None:
        return _validate_fragment(value)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def mask_api_key(api_key: str | None) -> str | None:
    """Only the last 4 chars survive; a key that short is masked entirely."""
    if not api_key:
        return None
    if len(api_key) <= 4:
        return "****"
    return "****" + api_key[-4:]


def scrub_endpoint(row: aiosqlite.Row) -> dict[str, Any]:
    """Endpoint row → response dict. The full ``api_key`` never leaves the server."""
    return {
        "id": row["id"],
        "name": row["name"],
        "base_url": row["base_url"],
        "api_key": mask_api_key(row["api_key"]),
        "output_cap_param": row["output_cap_param"],
        "send_include_usage": bool(row["send_include_usage"]),
        "reasoning_on_json": row["reasoning_on_json"],
        "reasoning_off_json": row["reasoning_off_json"],
        "created_at": row["created_at"],
    }


def _settings_dict(row: aiosqlite.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "endpoint_id": row["endpoint_id"],
        "model": row["model"],
        "enabled": bool(row["enabled"]),
        "context_length": row["context_length"],
        "vision": bool(row["vision"]),
        "max_output_tokens": row["max_output_tokens"],
        "extended_max_output_tokens": row["extended_max_output_tokens"],
        "display_name": row["display_name"],
        "reasoning_on_json": row["reasoning_on_json"],
        "reasoning_off_json": row["reasoning_off_json"],
    }


async def _endpoint_row(db: aiosqlite.Connection, endpoint_id: str) -> aiosqlite.Row:
    cursor = await db.execute("SELECT * FROM endpoints WHERE id = ?", (endpoint_id,))
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="no such endpoint")
    return row


@router.get("/endpoints")
async def list_endpoints(
    identity: AdminUser,
    db: DbConnection,
) -> list[dict[str, Any]]:
    """All endpoints, creation order, api_key masked."""
    cursor = await db.execute("SELECT * FROM endpoints ORDER BY created_at, rowid")
    return [scrub_endpoint(row) for row in await cursor.fetchall()]


@router.post("/endpoints", status_code=201)
async def create_endpoint(
    body: EndpointCreate,
    identity: AdminUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Create an endpoint (id: uuid4 hex). Base URLs are admin-supplied by
    design — that is the SSRF trust model."""
    endpoint_id = uuid.uuid4().hex
    await db.execute(
        """INSERT INTO endpoints
               (id, name, base_url, api_key, output_cap_param, send_include_usage,
                reasoning_on_json, reasoning_off_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            endpoint_id,
            body.name,
            body.base_url,
            body.api_key or None,
            body.output_cap_param,
            int(body.send_include_usage),
            body.reasoning_on_json,
            body.reasoning_off_json,
            _now(),
        ),
    )
    await db.commit()
    return scrub_endpoint(await _endpoint_row(db, endpoint_id))


@router.get("/endpoints/{endpoint_id}")
async def get_endpoint(
    endpoint_id: str,
    request: Request,
    identity: AdminUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Endpoint plus discovery merge: union of models listed live by the
    endpoint and models with existing settings rows.

    Response: scrubbed endpoint fields plus ``reachable`` and ``models:
    [{model, status, enabled, settings}]`` sorted by model id — ``new`` =
    listed without a settings row (disabled until configured), ``ok`` = listed
    with a row, ``not_listed`` = row whose model is absent from the live
    listing. Unreachable endpoint → ``reachable=False``, listed treated as
    empty, still 200: settings rows are NEVER auto-deleted, disappearance is
    often temporary.
    """
    row = await _endpoint_row(db, endpoint_id)
    try:
        listed = set(await list_models(dict(row), client=request.app.state.http))
        reachable = True
    except (UpstreamUnreachable, UpstreamRejected):
        listed = set()
        reachable = False
    cursor = await db.execute("SELECT * FROM model_settings WHERE endpoint_id = ?", (endpoint_id,))
    settings_by_model = {r["model"]: r for r in await cursor.fetchall()}

    models: list[dict[str, Any]] = []
    for model in sorted(listed | set(settings_by_model)):
        settings_row = settings_by_model.get(model)
        status: ModelStatus
        if settings_row is None:
            status = "new"
        elif model in listed:
            status = "ok"
        else:
            status = "not_listed"
        models.append(
            {
                "model": model,
                "status": status,
                "enabled": bool(settings_row["enabled"]) if settings_row else False,
                "settings": _settings_dict(settings_row) if settings_row else None,
            }
        )
    return {**scrub_endpoint(row), "reachable": reachable, "models": models}


@router.put("/endpoints/{endpoint_id}")
async def update_endpoint(
    endpoint_id: str,
    body: EndpointUpdate,
    identity: AdminUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Update per ``EndpointUpdate`` semantics; 404 on unknown id."""
    row = await _endpoint_row(db, endpoint_id)
    api_key = row["api_key"] if body.api_key is None else (body.api_key or None)
    await db.execute(
        """UPDATE endpoints
           SET name = ?, base_url = ?, api_key = ?, output_cap_param = ?,
               send_include_usage = ?, reasoning_on_json = ?, reasoning_off_json = ?
           WHERE id = ?""",
        (
            body.name,
            body.base_url,
            api_key,
            body.output_cap_param,
            int(body.send_include_usage),
            body.reasoning_on_json,
            body.reasoning_off_json,
            endpoint_id,
        ),
    )
    await db.commit()
    return scrub_endpoint(await _endpoint_row(db, endpoint_id))


@router.delete("/endpoints/{endpoint_id}", status_code=204)
async def delete_endpoint(
    endpoint_id: str,
    identity: AdminUser,
    db: DbConnection,
) -> None:
    """Delete an endpoint; its model_settings rows cascade. 409 while
    conversations still reference it (their pin must keep resolving)."""
    await _endpoint_row(db, endpoint_id)
    try:
        await db.execute("DELETE FROM endpoints WHERE id = ?", (endpoint_id,))
        await db.commit()
    except aiosqlite.IntegrityError:
        raise HTTPException(
            status_code=409, detail="conversations still reference this endpoint"
        ) from None


@router.put("/endpoints/{endpoint_id}/models/{model}")
async def upsert_model_settings(
    endpoint_id: str,
    model: str,
    body: ModelSettingsUpsert,
    identity: AdminUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Create or update the settings row for ``(endpoint_id, model)`` — this is
    how a discovered model becomes enabled/visible. 404 on unknown endpoint.
    The model need not be currently listed: enabling ahead of a model coming
    up is legitimate."""
    await _endpoint_row(db, endpoint_id)
    await db.execute(
        """INSERT INTO model_settings
               (id, endpoint_id, model, enabled, context_length, vision,
                max_output_tokens, extended_max_output_tokens, display_name,
                reasoning_on_json, reasoning_off_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(endpoint_id, model) DO UPDATE SET
               enabled = excluded.enabled,
               context_length = excluded.context_length,
               vision = excluded.vision,
               max_output_tokens = excluded.max_output_tokens,
               extended_max_output_tokens = excluded.extended_max_output_tokens,
               display_name = excluded.display_name,
               reasoning_on_json = excluded.reasoning_on_json,
               reasoning_off_json = excluded.reasoning_off_json""",
        (
            uuid.uuid4().hex,
            endpoint_id,
            model,
            int(body.enabled),
            body.context_length,
            int(body.vision),
            body.max_output_tokens,
            body.extended_max_output_tokens,
            body.display_name,
            body.reasoning_on_json,
            body.reasoning_off_json,
        ),
    )
    await db.commit()
    cursor = await db.execute(
        "SELECT * FROM model_settings WHERE endpoint_id = ? AND model = ?",
        (endpoint_id, model),
    )
    row = await cursor.fetchone()
    assert row is not None
    return _settings_dict(row)


@router.delete("/endpoints/{endpoint_id}/models/{model}", status_code=204)
async def delete_model_settings(
    endpoint_id: str,
    model: str,
    identity: AdminUser,
    db: DbConnection,
) -> None:
    """The explicit admin action that removes a settings row (nothing else
    ever deletes one, short of deleting the endpoint). 404 when no row exists."""
    cursor = await db.execute(
        "DELETE FROM model_settings WHERE endpoint_id = ? AND model = ?",
        (endpoint_id, model),
    )
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="no settings row for that model")
    await db.commit()
