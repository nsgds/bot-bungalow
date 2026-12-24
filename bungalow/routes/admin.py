"""Admin API: endpoints CRUD, model discovery merge, model_settings upsert
(with the M3.5 per-model reasoning struct), the reasoning-preset catalogue,
the configuration wizard (M3.5, replacing the M3 probe), the opt-in
context-length probe, shared prompt presets, the upload limits and the
Project Mode switch.

Admins manage endpoints, model settings, the shared presets, the limits and
the modes ONLY — no route here (or anywhere) reads another user's
conversations or prompts. The disk page (``routes.admin_disk``) adds
per-person sizes and the idle cleanups, which delete a person's chats or
projects without reading them. All routes gate on ``AdminUser`` (403). The
reasoning config lives per model (five struct columns validated by
``bungalow.reasoning``); there is no endpoint-level default and no
inheritance, and since M4 no bulk apply-a-preset-to-every-row either (M3.5
shipped one: a click that overwrote every row's Custom edits and un-badged
them all, on a page whose point is per-model verification; the wizard makes
per-row configuration a one-click job). Every model payload carries the
DERIVED ``verified`` badge (``reasoning.derive_verified`` against the
model's ``wizard_runs`` row); nothing is stored for it.
"""

import asyncio
import dataclasses
import json
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

import aiosqlite
import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StrictBool,
    StrictInt,
    field_validator,
    model_validator,
)

from bungalow import (
    attachments,
    availability,
    diskfull,
    filestore,
    limits,
    memory,
    modes,
    reasoning,
    upstream,
)
from bungalow.contextprobe import PROGRESS_KEY_SUFFIX, measure_context
from bungalow.db import DbConnection, connect, db_path
from bungalow.identity import AdminUser
from bungalow.log import PASSWORD_MASK, logger, mask_userinfo

# One definition of the prompt write shape and its bounds — the user routes,
# the conversation snapshot and the preset routes here must agree on them.
from bungalow.routes.prompts import PROMPTS_PER_OWNER_MAX, PromptIn, prompt_out
from bungalow.streamhub import hub
from bungalow.upstream import UpstreamRejected, UpstreamUnreachable, list_models
from bungalow.wizard import run_wizard

router = APIRouter(prefix="/api/admin")

ModelStatus = Literal["new", "ok", "not_listed"]


class EndpointCreate(BaseModel):
    name: str
    base_url: str  # without the /v1 suffix
    api_key: str | None = None
    output_cap_param: str = "max_tokens"
    send_include_usage: bool = True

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

    @field_validator("api_key")
    @classmethod
    def _api_key_sendable(cls, value: str | None) -> str | None:
        value = value.strip() if value is not None else None
        if value and upstream.bad_key(value):
            raise ValueError(
                "an API key holds plain characters only: check for a pasted … or a curly quote"
            )
        return value


class EndpointUpdate(EndpointCreate):
    """PUT semantics: replace the mutable fields. ``api_key=None`` keeps the
    stored key (so updates never require re-entering it); ``api_key=""`` clears it."""


OUTPUT_CAP_DEFAULT_MAX = 16384
OUTPUT_CAP_DEFAULT_MIN = 1024
# A bound on the stored per-picture cost, far above any encoder's page.
PICTURE_TOKENS_MAX = 1_000_000


def default_output_cap(context_length: int) -> int:
    """The cap a new row gets when the admin names none: a quarter of the
    window, at most 16384 (reply length is a property of replies, not of
    windows — models with an 8× spread of context lengths want much the
    same cap) and at least 1024 (a quarter of a 4k window would be a useless cap) —
    then bounded to half the window, so the default always satisfies the
    PUT rule even on a window below 2048, and floored at 1. Migration 008
    bounds existing rows the same way but keeps the admin's standard cap."""
    quarter = max(OUTPUT_CAP_DEFAULT_MIN, min(OUTPUT_CAP_DEFAULT_MAX, context_length // 4))
    return max(1, min(context_length // 2, quarter))


class ModelSettingsUpsert(BaseModel):
    """context_length is mandatory — the standard /v1/models schema carries no
    metadata, so the admin asserts it. It is a claim, not a tested fact.

    ``max_output_tokens`` (M5.2: the ONE cap — the ceiling on a reply AND
    what every gate reserves out of the window) must be at most HALF the
    context: the send route refuses a turn that does not fit the rest, so
    a cap that reserves most of the window would 422 every send while the
    row looked fine. Omitted, it defaults to a quarter of the window, at
    most 16384 and at least 1024 — the split an admin would pick by hand;
    an admin may set it above the quarter on purpose (a thinking-heavy
    small-window model), never above the half.

    The five reasoning-struct fields default to the *Always on*
    preset — a plain request, no composer control — and are validated by
    ``reasoning.validate_struct`` (422): a Custom edit cannot write a row
    the send path cannot resolve."""

    enabled: bool = False
    context_length: int = Field(gt=0)
    vision: bool = False
    # Project chats on this model are offered the file tools. None (omitted)
    # keeps the stored value — False on a new row — so an older admin tab or
    # a headless recipe that doesn't know the key can't switch it off.
    tools: bool | None = None
    # The model reads pictures a tool returns, and what one costs it (the
    # wizard's measured figure, never below the fixed estimate). Omitted or
    # null keeps the stored value, as ``tools`` does.
    tool_pictures: bool | None = None
    picture_tokens: int | None = Field(
        default=None, ge=attachments.IMAGE_TOKEN_ESTIMATE, le=PICTURE_TOKENS_MAX
    )
    max_output_tokens: int | None = Field(default=None, gt=0)
    display_name: str | None = None
    reasoning_shape: str = "none"
    reasoning_levels: list[str] = Field(default_factory=lambda: ["on"])
    reasoning_default: str = "on"
    reasoning_fragments: dict[str, Any] = Field(default_factory=lambda: {"on": {}})
    resend_reasoning: bool = False

    # M16: the cap was left blank, so it is the computed default and is
    # recomputed on every save (stored as ``max_output_is_default``).
    _cap_default: bool = PrivateAttr(default=False)

    @property
    def cap_is_default(self) -> bool:
        return self._cap_default

    @model_validator(mode="after")
    def _cap_leaves_room(self) -> "ModelSettingsUpsert":
        if self.max_output_tokens is None:
            self._cap_default = True
            self.max_output_tokens = default_output_cap(self.context_length)
        elif self.max_output_tokens < upstream.CLAMP_FLOOR_TOKENS:
            # The clamp floors the wire cap at CLAMP_FLOOR_TOKENS: a row cap
            # below it would never be the number sent.
            raise ValueError(
                f"max_output_tokens ({self.max_output_tokens}) must be at least "
                f"{upstream.CLAMP_FLOOR_TOKENS}"
            )
        elif self.max_output_tokens > self.context_length // 2:
            raise ValueError(
                f"max_output_tokens ({self.max_output_tokens}) must be at most half of "
                f"context_length ({self.context_length // 2}): the cap is reserved out of the "
                "context on every send, so a larger one leaves too little for the conversation"
            )
        return self

    @model_validator(mode="after")
    def _struct_resolves(self) -> "ModelSettingsUpsert":
        # InvalidStruct is a ValueError: pydantic maps it to a 422 naming the rule.
        reasoning.validate_struct(self.struct_values())
        return self

    def struct_values(self) -> dict[str, Any]:
        return {field: getattr(self, field) for field in reasoning.STRUCT_FIELDS}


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
    """Endpoint row → response dict. The full ``api_key`` is masked here, and
    upstream.py blanks an error body that echoes it (the wizard relays those
    bodies to the admin's browser), so no admin route returns the key. A
    password in ``base_url`` is masked too (``mask_userinfo``)."""
    return {
        "id": row["id"],
        "name": row["name"],
        "base_url": mask_userinfo(row["base_url"]),
        "api_key": mask_api_key(row["api_key"]),
        "output_cap_param": row["output_cap_param"],
        "send_include_usage": bool(row["send_include_usage"]),
        "created_at": row["created_at"],
    }


def _settings_dict(row: aiosqlite.Row, run: aiosqlite.Row | None) -> dict[str, Any]:
    """A model_settings row plus its derived badge; the struct as wire values
    (levels a list, fragments an object). ``run`` is the model's
    ``wizard_runs`` row or None."""
    config = reasoning.config_from_row(row)
    return {
        "id": row["id"],
        "endpoint_id": row["endpoint_id"],
        "model": row["model"],
        "enabled": bool(row["enabled"]),
        "context_length": row["context_length"],
        "vision": bool(row["vision"]),
        "tools": bool(row["tools"]),
        "tool_pictures": bool(row["tool_pictures"]),
        "picture_tokens": row["picture_tokens"],
        "max_output_tokens": row["max_output_tokens"],
        "max_output_is_default": bool(row["max_output_is_default"]),
        "display_name": row["display_name"],
        **config.values(),
        "verified": reasoning.derive_verified(row, run),
    }


async def _endpoint_row(db: aiosqlite.Connection, endpoint_id: str) -> aiosqlite.Row:
    """A live endpoint; a removed one is 404 like an unknown id."""
    cursor = await db.execute(
        "SELECT * FROM endpoints WHERE id = ? AND removed_at IS NULL", (endpoint_id,)
    )
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="no such endpoint")
    return row


# The badge needs these three columns and nothing else; ``report`` is the fat
# one (an upstream-shaped blob per model) and only the progress GET reads it
# back, so neither of the badge's two readers pulls it.
BADGE_COLUMNS = "ran_at, proposed, unmeasured"


async def _wizard_run_row(
    db: aiosqlite.Connection, endpoint_id: str, model: str
) -> aiosqlite.Row | None:
    cursor = await db.execute(
        f"SELECT {BADGE_COLUMNS} FROM wizard_runs WHERE endpoint_id = ? AND model = ?",
        (endpoint_id, model),
    )
    return await cursor.fetchone()


async def _settings_out(db: aiosqlite.Connection, endpoint_id: str, model: str) -> dict[str, Any]:
    cursor = await db.execute(
        "SELECT * FROM model_settings WHERE endpoint_id = ? AND model = ?",
        (endpoint_id, model),
    )
    row = await cursor.fetchone()
    assert row is not None
    return _settings_dict(row, await _wizard_run_row(db, endpoint_id, model))


@router.get("/endpoints")
async def list_endpoints(
    identity: AdminUser,
    db: DbConnection,
) -> list[dict[str, Any]]:
    """All endpoints, creation order, api_key masked; ``chats`` as in the
    detail, without its upstream listing (the removal confirm reads it)."""
    cursor = await db.execute(
        "SELECT e.*, (SELECT COUNT(*) FROM conversations c WHERE c.endpoint_id = e.id) AS chats"
        " FROM endpoints e WHERE e.removed_at IS NULL ORDER BY e.created_at, e.rowid"
    )
    return [{**scrub_endpoint(row), "chats": row["chats"]} for row in await cursor.fetchall()]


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
               (id, name, base_url, api_key, output_cap_param, send_include_usage, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            endpoint_id,
            body.name,
            body.base_url,
            body.api_key or None,
            body.output_cap_param,
            int(body.send_include_usage),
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

    Response: scrubbed endpoint fields plus ``reachable``, ``key_unusable``
    (the stored key holds a character no header carries) and ``models:
    [{model, status, enabled, settings, runs}]`` sorted by model id — ``new`` =
    listed without a settings row (disabled until configured), ``ok`` = listed
    with a row, ``not_listed`` = row whose model is absent from the live
    listing. ``settings`` carries the struct and the derived ``verified``
    badge. Unreachable endpoint → ``reachable=False``, listed treated as
    empty, still 200: settings rows are NEVER auto-deleted, disappearance is
    often temporary. ``chats``: how many conversations use it (a count,
    for the removal confirm).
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
    cursor = await db.execute(
        f"SELECT model, {BADGE_COLUMNS} FROM wizard_runs WHERE endpoint_id = ?", (endpoint_id,)
    )
    runs_by_model = {r["model"]: r for r in await cursor.fetchall()}
    cursor = await db.execute(
        "SELECT model, ran_at FROM context_probes WHERE endpoint_id = ?", (endpoint_id,)
    )
    probes_by_model = {r["model"]: r["ran_at"] for r in await cursor.fetchall()}
    progress = request.app.state.wizard_progress
    started = request.app.state.run_started_at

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
                "settings": (
                    _settings_dict(settings_row, runs_by_model.get(model)) if settings_row else None
                ),
                # What is in flight or stored for the row, so a page
                # that comes back restores "Running…" / "Report ready"
                # without a poll per model. ``ran_at`` is the stored result's
                # (the wizard's, only a real run's — the M3.5 placeholder
                # row has none); the page decides seen/unseen against it.
                "runs": {
                    "wizard": {
                        **_in_flight(progress, started, (endpoint_id, model)),
                        "ran_at": (
                            runs_by_model[model]["ran_at"] if model in runs_by_model else None
                        ),
                    },
                    "probe": {
                        **_in_flight(progress, started, (endpoint_id, model, PROGRESS_KEY_SUFFIX)),
                        "ran_at": probes_by_model.get(model),
                    },
                },
            }
        )
    cursor = await db.execute(
        "SELECT COUNT(*) FROM conversations WHERE endpoint_id = ?", (endpoint_id,)
    )
    chats = int((await cursor.fetchone())[0])
    return {
        **scrub_endpoint(row),
        "reachable": reachable,
        "key_unusable": upstream.bad_key(row["api_key"] or ""),
        "models": models,
        "chats": chats,
    }


@router.put("/endpoints/{endpoint_id}")
async def update_endpoint(
    endpoint_id: str,
    body: EndpointUpdate,
    identity: AdminUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Update per ``EndpointUpdate`` semantics; 404 on unknown id. The
    ``base_url`` the GET returned, its password masked, keeps the stored
    one; any other URL with a masked password is 422 (the password must be
    entered again)."""
    row = await _endpoint_row(db, endpoint_id)
    api_key = row["api_key"] if body.api_key is None else (body.api_key or None)
    base_url = body.base_url
    if f":{PASSWORD_MASK}@" in base_url:
        if base_url != mask_userinfo(row["base_url"]):
            raise HTTPException(status_code=422, detail="Enter the endpoint's password again.")
        base_url = row["base_url"]
    await db.execute(
        """UPDATE endpoints
           SET name = ?, base_url = ?, api_key = ?, output_cap_param = ?, send_include_usage = ?
           WHERE id = ? AND removed_at IS NULL""",
        (
            body.name,
            base_url,
            api_key,
            body.output_cap_param,
            int(body.send_include_usage),
            endpoint_id,
        ),
    )
    await db.commit()
    return scrub_endpoint(await _endpoint_row(db, endpoint_id))


@router.delete("/endpoints/{endpoint_id}", status_code=204)
async def delete_endpoint(
    endpoint_id: str,
    request: Request,
    identity: AdminUser,
    db: DbConnection,
) -> None:
    """Delete an endpoint. Unused, the row goes and its model_settings
    rows, wizard runs and context probes cascade. Used by conversations
    (the hard delete fails on their foreign key — tried first, so a chat
    created meanwhile still lands here), it is removed instead (M16): the
    row stays so those chats resolve, read-only (availability
    ``endpoint_removed``), with its address and key erased and its model
    rows, runs and probes deleted; it goes once no chat uses it
    (``deletion.sweep_removed_endpoints``). Either way, after the commit,
    a context probe or wizard run against it is stopped, and for a removal
    every generation and pre-flight of its chats is stopped as a Stop
    would. 204 both ways."""
    await _endpoint_row(db, endpoint_id)
    removed = False
    try:
        await db.execute(
            "DELETE FROM endpoints WHERE id = ? AND removed_at IS NULL", (endpoint_id,)
        )
        await db.commit()
    except aiosqlite.IntegrityError:
        await db.rollback()
        await _remove_endpoint(db, endpoint_id)
        removed = True
    for key, run in list(request.app.state.probe_runs.items()):
        if key[0] == endpoint_id:
            run["cancel"].set()
    for key, task in list(request.app.state.wizard_tasks.items()):
        if key[0] == endpoint_id:
            task.cancel()
    if removed:
        await _stop_endpoint_turns(db, endpoint_id)


async def _remove_endpoint(db: aiosqlite.Connection, endpoint_id: str) -> None:
    """The soft delete, one transaction: from its commit on, availability
    refuses every chat on it."""
    await db.execute("BEGIN IMMEDIATE")
    try:
        await db.execute(
            "UPDATE endpoints SET removed_at = ?, base_url = '', api_key = NULL"
            " WHERE id = ? AND removed_at IS NULL",
            (_now(), endpoint_id),
        )
        for table in ("model_settings", "wizard_runs", "context_probes"):
            await db.execute(f"DELETE FROM {table} WHERE endpoint_id = ?", (endpoint_id,))
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    logger.info("endpoint removed with chats still on it: %s", endpoint_id)


async def _stop_endpoint_turns(db: aiosqlite.Connection, endpoint_id: str) -> None:
    """Every turn already past its availability check on a removed endpoint
    is registered (a pre-flight before the check, a generation after), so
    stopping both after the commit leaves none; a reply already being
    stored lands whole (cancel-after-persist is a no-op)."""
    cursor = await db.execute(
        "SELECT id FROM conversations WHERE endpoint_id = ?", (endpoint_id,)
    )
    chats = {row["id"] for row in await cursor.fetchall()}
    for generation in hub.generations():
        if generation.endpoint_id == endpoint_id or generation.conversation_id in chats:
            hub.cancel(generation.conversation_id, reason="stop")
    for chat in chats:
        hub.stop_preflights(chat, reason="stop")


# ``{model:path}`` on the per-model routes: engines list HF-style ids
# (``org/name``), the client percent-encodes the segment and Starlette decodes
# it BEFORE matching, so the default convertor (no ``/``) never matched such
# an id — the request fell through to the SPA catch-all. Each suffix
# (``/wizard``, ``/measure-context``) still anchors its route; the residual
# ambiguity is a model literally named ``a/wizard`` or ``a/measure-context``,
# whose request resolves against the suffix's route.
@router.put("/endpoints/{endpoint_id}/models/{model:path}")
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
    up is legitimate. The response carries the derived ``verified`` badge:
    a row equal to the wizard's last proposal is verified at once, an edit
    to a measured field un-badges it. ``tools``, ``tool_pictures`` and
    ``picture_tokens`` omitted (or null) keep the stored values (False,
    False and NULL on a new row); every other field is replaced."""
    if not model:
        # The path convertor also matches an empty segment (``…/models/``).
        raise HTTPException(status_code=422, detail="model id required")
    await _endpoint_row(db, endpoint_id)
    columns = reasoning.validate_struct(body.struct_values()).columns()
    # Named parameters: ``tools`` and ``tool_pictures`` may be None (keep),
    # and their columns are NOT NULL — a bound None would fail the insert
    # before the conflict resolves; ``picture_tokens`` None keeps it too.
    await db.execute(
        """INSERT INTO model_settings
               (id, endpoint_id, model, enabled, context_length, vision, tools,
                tool_pictures, picture_tokens, max_output_tokens, max_output_is_default,
                display_name, reasoning_shape, reasoning_levels, reasoning_default,
                reasoning_fragments, resend_reasoning)
           SELECT :id, :endpoint_id, :model, :enabled, :context_length, :vision,
                  COALESCE(:tools, 0), COALESCE(:tool_pictures, 0), :picture_tokens,
                  :max_output_tokens, :max_output_is_default, :display_name,
                  :reasoning_shape, :reasoning_levels, :reasoning_default,
                  :reasoning_fragments, :resend_reasoning
            WHERE EXISTS (SELECT 1 FROM endpoints
                           WHERE id = :endpoint_id AND removed_at IS NULL)
           ON CONFLICT(endpoint_id, model) DO UPDATE SET
               enabled = excluded.enabled,
               context_length = excluded.context_length,
               vision = excluded.vision,
               tools = CASE WHEN :tools IS NULL THEN model_settings.tools
                            ELSE excluded.tools END,
               tool_pictures = CASE WHEN :tool_pictures IS NULL THEN model_settings.tool_pictures
                                    ELSE excluded.tool_pictures END,
               picture_tokens = COALESCE(:picture_tokens, model_settings.picture_tokens),
               max_output_tokens = excluded.max_output_tokens,
               max_output_is_default = excluded.max_output_is_default,
               display_name = excluded.display_name,
               reasoning_shape = excluded.reasoning_shape,
               reasoning_levels = excluded.reasoning_levels,
               reasoning_default = excluded.reasoning_default,
               reasoning_fragments = excluded.reasoning_fragments,
               resend_reasoning = excluded.resend_reasoning""",
        {
            "id": uuid.uuid4().hex,
            "endpoint_id": endpoint_id,
            "model": model,
            "enabled": int(body.enabled),
            "context_length": body.context_length,
            "vision": int(body.vision),
            "tools": None if body.tools is None else int(body.tools),
            "tool_pictures": None if body.tool_pictures is None else int(body.tool_pictures),
            "picture_tokens": body.picture_tokens,
            "max_output_tokens": body.max_output_tokens,
            "max_output_is_default": int(body.cap_is_default),
            "display_name": body.display_name,
            **columns,
        },
    )
    await db.commit()
    cursor = await db.execute(
        "SELECT 1 FROM model_settings WHERE endpoint_id = ? AND model = ?", (endpoint_id, model)
    )
    if await cursor.fetchone() is None:
        raise HTTPException(status_code=404, detail="no such endpoint")
    return await _settings_out(db, endpoint_id, model)


@router.delete("/endpoints/{endpoint_id}/models/{model:path}", status_code=204)
async def delete_model_settings(
    endpoint_id: str,
    model: str,
    identity: AdminUser,
    db: DbConnection,
) -> None:
    """The explicit admin action that removes a settings row (nothing else
    ever deletes one, short of deleting the endpoint). 404 when no row
    exists. The model's wizard run stays: it measured the model on the
    endpoint, not the row, so a re-created row that matches it is verified
    at once."""
    cursor = await db.execute(
        "DELETE FROM model_settings WHERE endpoint_id = ? AND model = ?",
        (endpoint_id, model),
    )
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="no settings row for that model")
    await db.commit()


async def store_context_probe(
    db: aiosqlite.Connection, endpoint_id: str, model: str, ran_at: str, result: dict[str, Any]
) -> None:
    """Upsert the model's ``context_probes`` row: a re-run replaces
    the previous result. ``model_settings`` is never touched here."""
    await db.execute(
        """INSERT INTO context_probes (endpoint_id, model, ran_at, result)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(endpoint_id, model) DO UPDATE SET
               ran_at = excluded.ran_at, result = excluded.result""",
        (endpoint_id, model, ran_at, json.dumps(result)),
    )


async def _stored_probe(
    db: aiosqlite.Connection, endpoint_id: str, model: str
) -> aiosqlite.Row | None:
    cursor = await db.execute(
        "SELECT ran_at, result FROM context_probes WHERE endpoint_id = ? AND model = ?",
        (endpoint_id, model),
    )
    return await cursor.fetchone()


async def store_wizard_run(
    db: aiosqlite.Connection, endpoint_id: str, model: str, result: dict[str, Any]
) -> None:
    """Upsert the model's ``wizard_runs`` row from a ``run_wizard`` result. A
    run without a proposal (step 1 or 2 failed) stores its report and
    ``ran_at`` only, keeping the previous ``proposed``/``unmeasured`` — a
    down endpoint must not un-badge a row; a completed run replaces them."""
    report = json.dumps(result["report"])
    if result["proposed"] is None:
        await db.execute(
            """INSERT INTO wizard_runs (endpoint_id, model, ran_at, report, proposed, unmeasured)
               VALUES (?, ?, ?, ?, NULL, '[]')
               ON CONFLICT(endpoint_id, model) DO UPDATE SET
                   ran_at = excluded.ran_at, report = excluded.report""",
            (endpoint_id, model, result["ran_at"], report),
        )
        return
    await db.execute(
        """INSERT INTO wizard_runs (endpoint_id, model, ran_at, report, proposed, unmeasured)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(endpoint_id, model) DO UPDATE SET
               ran_at = excluded.ran_at, report = excluded.report,
               proposed = excluded.proposed, unmeasured = excluded.unmeasured""",
        (
            endpoint_id,
            model,
            result["ran_at"],
            report,
            json.dumps(result["proposed"]),
            json.dumps(result["unmeasured"]),
        ),
    )


def _claim_in_flight(
    progress: dict[tuple[str, ...], Any],
    started_at: dict[tuple[str, ...], str],
    endpoint_id: str,
    model: str,
    suffix: str | None,
) -> tuple[str, ...]:
    """Take the in-flight slot for ``(endpoint_id, model)`` and return its key,
    or 409 ``already_running`` when the wizard's key or the probe's is already
    taken.

    Both long admin actions run against ONE engine, so they refuse each other
    and themselves: the page disables its own buttons, but a second tab, a
    second admin or curl reaches the route anyway, and two runs would race a
    full-window prefill (and the wizard PERSISTS what it measured). The probe
    parks under a suffixed key so the progress GET, which reads the plain one,
    still reports "no wizard run".
    """
    key = (endpoint_id, model) if suffix is None else (endpoint_id, model, suffix)
    if (endpoint_id, model) in progress or (endpoint_id, model, PROGRESS_KEY_SUFFIX) in progress:
        raise HTTPException(status_code=409, detail={"error": "already_running"})
    progress[key] = [] if suffix is None else True
    # When the run started, so a page that comes back to it can show
    # a true elapsed clock. Popped with the slot (_release_in_flight).
    started_at[key] = _now()
    return key


def _release_in_flight(
    progress: dict[tuple[str, ...], Any],
    started_at: dict[tuple[str, ...], str],
    key: tuple[str, ...],
) -> None:
    progress.pop(key, None)
    started_at.pop(key, None)


def _in_flight(
    progress: dict[tuple[str, ...], Any],
    started_at: dict[tuple[str, ...], str],
    key: tuple[str, ...],
) -> dict[str, Any]:
    """The detail's per-row run state: ``{running, started_at}``."""
    running = key in progress
    return {"running": running, "started_at": started_at.get(key) if running else None}


@router.post("/endpoints/{endpoint_id}/models/{model:path}/wizard")
async def run_model_wizard(
    endpoint_id: str,
    model: str,
    request: Request,
    identity: AdminUser,
    db: DbConnection,
) -> dict[str, Any]:
    """The M3.5 configuration wizard: run ``bungalow.wizard`` against the
    model and return ``{ran_at, report, proposed, unmeasured}``, persisted
    in ``wizard_runs`` (a report-only run keeps the previous proposal). Any
    model, settings row or not — 404 for an unknown endpoint, 422 for an
    empty model id, 409 ``{"error": "already_running"}`` while another
    wizard run or a context probe is in flight for the same model (see
    ``_claim_in_flight``). Otherwise 200 once the endpoint resolves:
    upstream misbehaviour of any kind lands in the report, never as an error
    status. Never writes ``model_settings``. Bodyless; the client still
    sends ``Content-Type: application/json`` (the CSRF rule). Runs for
    minutes on a slow model: the per-request bound is the only one."""
    if not model:
        raise HTTPException(status_code=422, detail="model id required")
    endpoint = await _endpoint_row(db, endpoint_id)
    cursor = await db.execute(
        "SELECT * FROM model_settings WHERE endpoint_id = ? AND model = ?",
        (endpoint_id, model),
    )
    row = await cursor.fetchone()
    progress: dict[tuple[str, ...], Any] = request.app.state.wizard_progress
    started_at: dict[tuple[str, ...], str] = request.app.state.run_started_at
    key = _claim_in_flight(progress, started_at, endpoint_id, model, None)
    wizard_tasks: dict[tuple[str, ...], asyncio.Task[Any]] = request.app.state.wizard_tasks
    try:
        run = asyncio.create_task(
            run_wizard(
                dict(endpoint),
                model,
                dict(row) if row else None,
                client=request.app.state.http,
                on_step=lambda steps: progress.__setitem__(key, steps),
                max_image_dim=request.app.state.settings.max_image_dim,
            )
        )
        wizard_tasks[key] = run
        try:
            result = await run
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            # Stopped by the endpoint's removal, not by this request going away.
            raise HTTPException(
                status_code=409, detail={"error": "endpoint_removed"}
            ) from None
        finally:
            wizard_tasks.pop(key, None)
        # The endpoint may have been deleted while the wizard ran; its runs
        # cascade away with it, and a row for a gone endpoint must not appear.
        cursor = await db.execute(
            "SELECT 1 FROM endpoints WHERE id = ? AND removed_at IS NULL", (endpoint_id,)
        )
        if await cursor.fetchone() is not None:
            await store_wizard_run(db, endpoint_id, model, result)
            await db.commit()
    finally:
        # Whatever ends the run — the result, a cancel when the admin's
        # request goes away — the run is no longer in flight. Released AFTER
        # the store: a page polling the progress route reads the
        # stored report the moment ``running`` turns false, and must never
        # find the PREVIOUS run's report there instead.
        _release_in_flight(progress, started_at, key)
        availability.activity.ended(endpoint_id)
    return result


@router.get("/endpoints/{endpoint_id}/models/{model:path}/wizard")
async def model_wizard_progress(
    endpoint_id: str,
    model: str,
    request: Request,
    identity: AdminUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Progress of the wizard run in flight for this model, for the page that
    started it: ``{running, started_at, steps: [{id, status, detail}], run}``
    — the steps that have FINISHED, in run order, without their evidence.
    When nothing is in flight, ``run`` is the STORED report in the
    POST's shape (``{ran_at, report, proposed, unmeasured}``), so a page that
    left and came back — or whose run landed while it was away — reads the
    result here; None while running, and None when the row's only report is
    the M3.5 migration's placeholder (``ran_at`` NULL) or there is none.
    Read-only. 404 on an unknown endpoint, as the POST does."""
    if not model:
        raise HTTPException(status_code=422, detail="model id required")
    await _endpoint_row(db, endpoint_id)
    key = (endpoint_id, model)
    steps = request.app.state.wizard_progress.get(key)
    state = _in_flight(request.app.state.wizard_progress, request.app.state.run_started_at, key)
    run: dict[str, Any] | None = None
    if steps is None:
        cursor = await db.execute(
            "SELECT ran_at, report, proposed, unmeasured FROM wizard_runs"
            " WHERE endpoint_id = ? AND model = ? AND ran_at IS NOT NULL",
            (endpoint_id, model),
        )
        stored = await cursor.fetchone()
        if stored is not None:
            run = {
                "ran_at": stored["ran_at"],
                "report": json.loads(stored["report"]),
                "proposed": json.loads(stored["proposed"]) if stored["proposed"] else None,
                "unmeasured": json.loads(stored["unmeasured"] or "[]"),
            }
    return {**state, "steps": list(steps or []), "run": run}


@router.post("/endpoints/{endpoint_id}/models/{model:path}/measure-context", status_code=202)
async def measure_model_context(
    endpoint_id: str,
    model: str,
    request: Request,
    identity: AdminUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Start the opt-in context-length probe (``bungalow.contextprobe``) as
    a run the SERVER owns, and answer 202 ``{running: true, started_at}`` at
    once: the page polls the GET twin for the steps as they land and for the
    result, which is persisted in ``context_probes`` with its ``ran_at`` (a
    re-run replacing the previous one); ``model_settings`` is never written.
    The run has no time bound of its own — a full-window prefill is minutes
    on a slow model — and is stopped by ``POST …/measure-context/cancel``,
    which keeps what was measured so far. Its own button, never a wizard step: it puts a
    full-window prompt through the engine. 404 for an unknown endpoint, 422
    for an empty model id, 409 ``{"error": "already_running"}`` while a
    wizard run or another probe is in flight for the same model (both park
    in ``app.state.wizard_progress``; the probe under a suffixed key the
    progress GET does not read, its value the live ``{steps, current}``).
    Bodyless; the client still sends ``Content-Type: application/json`` (the
    CSRF rule)."""
    if not model:
        raise HTTPException(status_code=422, detail="model id required")
    endpoint = await _endpoint_row(db, endpoint_id)
    cursor = await db.execute(
        "SELECT * FROM model_settings WHERE endpoint_id = ? AND model = ?",
        (endpoint_id, model),
    )
    row = await cursor.fetchone()
    app = request.app
    progress: dict[tuple[str, ...], Any] = app.state.wizard_progress
    started_at: dict[tuple[str, ...], str] = app.state.run_started_at
    key = _claim_in_flight(progress, started_at, endpoint_id, model, PROGRESS_KEY_SUFFIX)
    progress[key] = {"steps": [], "current": None}
    cancel = asyncio.Event()
    task = asyncio.create_task(
        _run_context_probe(app, key, dict(endpoint), model, dict(row) if row else None, cancel)
    )
    app.state.probe_runs[key] = {"task": task, "cancel": cancel}
    return {"running": True, "started_at": started_at[key]}


async def _run_context_probe(
    app: Any,
    key: tuple[str, ...],
    endpoint: dict[str, Any],
    model: str,
    row: dict[str, Any] | None,
    cancel: asyncio.Event,
) -> None:
    """The probe's task: run, store on its OWN connection (the request that
    started it is long gone), then release the claim — after the store, so a
    poll never reads the previous result as this run's. A failure inside
    stores nothing and still releases; the page reads the run as ended
    without a result."""
    progress: dict[tuple[str, ...], Any] = app.state.wizard_progress
    started_at: dict[tuple[str, ...], str] = app.state.run_started_at
    endpoint_id, _model, _suffix = key

    def publish(steps: list[dict[str, Any]], current: int | None) -> None:
        progress[key] = {
            "steps": steps,
            "current": None if current is None else {"tokens": current, "since": _now()},
        }

    try:
        result = await measure_context(
            endpoint, model, row, client=app.state.http, cancel=cancel, on_step=publish
        )
        result = {"ran_at": _now(), **result}
        conn = await connect(db_path(app.state.settings.data_dir))
        try:
            cursor = await conn.execute(
                "SELECT 1 FROM endpoints WHERE id = ? AND removed_at IS NULL", (endpoint_id,)
            )
            if await cursor.fetchone() is not None:
                try:
                    await store_context_probe(conn, endpoint_id, model, result["ran_at"], result)
                    await conn.commit()
                except aiosqlite.IntegrityError:
                    # The endpoint went between the check and the insert: the
                    # row would have cascaded away anyway.
                    logger.info("context probe result dropped: endpoint deleted mid-run")
        finally:
            await conn.close()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — a background task has nobody to raise to
        logger.error("context probe run failed: %s", type(exc).__name__)
    finally:
        # Released after the store, like the wizard's (see there).
        _release_in_flight(progress, started_at, key)
        app.state.probe_runs.pop(key, None)
        availability.activity.ended(endpoint_id)


@router.post("/endpoints/{endpoint_id}/models/{model:path}/measure-context/cancel", status_code=202)
async def cancel_model_context_probe(
    endpoint_id: str,
    model: str,
    request: Request,
    identity: AdminUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Stop the probe in flight for this model: the request being prefilled
    is closed (the engine releases its slot), the run records a ``cancelled``
    step and lands with the largest size accepted so far, marked stopped
    early — the page's poll reads that landing like any other. 202
    ``{cancelling: true}``; 404 for an unknown endpoint, 404 ``{"error":
    "not_running"}`` when nothing is in flight, 422 for an empty model id.
    Bodyless with the JSON content type, like the start. A POST on a
    sub-path rather than a DELETE on the probe's own: the settings row's
    ``DELETE …/models/{model:path}`` is greedy and registered first, so a
    DELETE ending in ``/measure-context`` would delete a row named that.
    Also the way out of a wedged engine, which used to hold the claim (409
    on every re-run) until a restart."""
    if not model:
        raise HTTPException(status_code=422, detail="model id required")
    # The run first, the endpoint second: a run whose endpoint was deleted
    # under it must still be stoppable (deletion stops it too, belt and braces).
    run = request.app.state.probe_runs.get((endpoint_id, model, PROGRESS_KEY_SUFFIX))
    if run is None:
        await _endpoint_row(db, endpoint_id)
        raise HTTPException(status_code=404, detail={"error": "not_running"})
    run["cancel"].set()
    return {"cancelling": True}


@router.get("/endpoints/{endpoint_id}/models/{model:path}/measure-context")
async def model_context_probe(
    endpoint_id: str,
    model: str,
    request: Request,
    identity: AdminUser,
    db: DbConnection,
) -> dict[str, Any]:
    """The probe's state for the page that started it and for one that left
    and came back — ``{running, started_at, progress, result}``: while
    running, ``progress`` is the live ``{steps, current: {tokens, since} |
    null}`` and ``result`` None; otherwise ``result`` is the STORED result
    (``ran_at`` included) or None when the model was never probed, and
    ``progress`` None. 404 on an unknown endpoint."""
    if not model:
        raise HTTPException(status_code=422, detail="model id required")
    await _endpoint_row(db, endpoint_id)
    key = (endpoint_id, model, PROGRESS_KEY_SUFFIX)
    state = _in_flight(request.app.state.wizard_progress, request.app.state.run_started_at, key)
    result: dict[str, Any] | None = None
    progress: dict[str, Any] | None = None
    if state["running"]:
        live = request.app.state.wizard_progress.get(key)
        progress = live if isinstance(live, dict) else {"steps": [], "current": None}
    else:
        stored = await _stored_probe(db, endpoint_id, model)
        if stored is not None:
            result = json.loads(stored["result"])
    return {**state, "progress": progress, "result": result}


class LimitsIn(BaseModel):
    """``PUT /api/admin/settings``. A key OMITTED is left alone; a key sent
    as ``null`` clears its override (the env default applies again) — the
    route tells the two apart with ``exclude_unset``. A value outside
    ``limits.BOUNDS`` (the floor and the hard cap) is 422 here; above the
    container's current ceiling it is 422 in the route; an unknown key is
    422."""

    model_config = ConfigDict(extra="forbid")

    max_upload_mb: StrictInt | None = Field(default=None)
    pdf_max_pages: StrictInt | None = Field(default=None)
    project_file_max_mb: StrictInt | None = Field(default=None)
    project_quota_mb: StrictInt | None = Field(default=None)
    min_free_disk_mb: StrictInt | None = Field(default=None)
    max_tool_steps: StrictInt | None = Field(default=None)
    max_file_changes: StrictInt | None = Field(default=None)
    max_messages: StrictInt | None = Field(default=None)
    hop_budget: StrictInt | None = Field(default=None)
    auto_cap: StrictInt | None = Field(default=None)

    @model_validator(mode="after")
    def _within_bounds(self) -> "LimitsIn":
        for key, (_, low, high) in limits.BOUNDS.items():
            value = getattr(self, key)
            if value is not None and not low <= value <= high:
                raise ValueError(f"{key} must be between {low} and {high}")
        return self


async def _with_storage(
    report: dict[str, Any], request: Request, db: aiosqlite.Connection
) -> dict[str, Any]:
    """The report plus ``storage``: app-wide figures only, never a user's —
    the project store's bytes, the preview cache (``cache_swept_at`` is when
    it was last measured, by a sweep or a clear; null before the first) and
    the janitor's brake, the data disk's free space and whether uploads are
    paused below the floor. Per-person sizes are the disk page's
    (``routes.admin_disk``). Plus ``integrity``: this start's database
    check (``db.Integrity``), never stored."""
    state = request.app.state
    data_dir = state.settings.data_dir
    async with db.execute("SELECT COALESCE(SUM(size), 0) FROM file_blobs") as cursor:
        store_bytes = int((await cursor.fetchone())[0])
    min_free = report["limits"]["min_free_disk_mb"]["value"] * filestore.MIB
    janitor = state.store_janitor
    return {
        **report,
        "storage": {
            "store_bytes": store_bytes,
            "cache_bytes": janitor["cache_bytes"],
            "cache_swept_at": janitor["cache_measured_at"],
            "data_free_bytes": filestore.free_bytes(data_dir),
            "low_disk": not filestore.disk_ok(data_dir, state.store_uploads, min_free),
            "janitor_brake": janitor["brake"],
        },
        **(
            {"integrity": dataclasses.asdict(state.integrity)}
            if getattr(state, "integrity", None) is not None
            else {}
        ),
        "outside_volume": getattr(state, "outside_volume", False),
        "disk_full": getattr(state, "start_unfinished", False)
        or diskfull.nothing_left(state.settings.data_dir),
    }


@router.get("/settings")
async def get_limits(request: Request, identity: AdminUser, db: DbConnection) -> dict[str, Any]:
    """M8.7/M8.8: ``{limits: {max_upload_mb: {value, saved, default, floor,
    ceiling, source, clamped}, pdf_max_pages: {…}, project_file_max_mb: {…},
    project_quota_mb: {…}, min_free_disk_mb: {…}, max_tool_steps: {…},
    max_file_changes: {…}, max_messages: {…}},
    memory: {limit_bytes,
    source, send_budget_bytes, max_image_bytes}, storage: {store_bytes,
    cache_bytes, cache_swept_at, data_free_bytes, low_disk, janitor_brake},
    integrity: {ok, problems, checked_at}, outside_volume, disk_full}``
    (``outside_volume``: the data goes with the container,
    ``config.outside_volume``; ``disk_full``: nothing is left on the data disk, or
    the start couldn't be finished for that)
    — the caps in force, what was saved, the env defaults, the ceilings
    (the container's memory for the first two, the hard cap for the disk
    keys), that memory, and the file store's app-wide figures."""
    report = await limits.effective(db, request.app.state.settings)
    return await _with_storage(report, request, db)


@router.put("/settings")
async def put_limits(
    body: LimitsIn, request: Request, identity: AdminUser, db: DbConnection
) -> dict[str, Any]:
    """Set or clear (null) the given overrides; returns the effective set.
    Applies to the next upload — nothing restarts. A value above the
    container's current ceiling is 422 naming it."""
    changes = body.model_dump(exclude_unset=True)
    tops = limits.ceilings(memory.limit_bytes()[0])
    for key, value in changes.items():
        ceiling = limits.ceiling_of(key, tops)
        if value is not None and value > ceiling:
            raise HTTPException(
                status_code=422,
                detail=f"{key} may be at most {ceiling} at this container's memory",
            )
    await limits.write(db, changes)
    logger.info("admin limits updated by %s: %s", identity.uid, changes)
    report = await limits.effective(db, request.app.state.settings)
    # The automatic cap in force before this returns, and a look at once.
    request.app.state.scheduler.set_cap(report["limits"]["auto_cap"]["value"])
    return await _with_storage(report, request, db)


class ModesIn(BaseModel):
    """``PUT /api/admin/modes``: every switch, as a strict boolean."""

    model_config = ConfigDict(extra="forbid")

    project: StrictBool


@router.get("/modes")
async def get_modes(identity: AdminUser, db: DbConnection) -> dict[str, bool]:
    """``{project}`` — Simple Mode has no switch."""
    return await modes.current(db)


@router.put("/modes")
async def put_modes(
    body: ModesIn, request: Request, identity: AdminUser, db: DbConnection
) -> dict[str, bool]:
    """Turn Project Mode on or off; returns ``{project}``. Nothing is
    rewritten or deleted: off refuses new requests — and the scheduler,
    woken here, stops the automatic replies running and pauses what waits —
    and on brings everything back as it was, automatic replies waiting for
    their Resume."""
    await modes.write_project(db, body.project)
    logger.info(
        "admin modes updated by %s: project=%s", identity.uid, "on" if body.project else "off"
    )
    request.app.state.scheduler.wake()
    return await modes.current(db)


@router.get("/reasoning-presets")
async def list_reasoning_presets(identity: AdminUser) -> list[dict[str, Any]]:
    """The shipped reasoning-preset catalogue — ``[{id, label, description,
    values}]``, ``values`` being the five struct fields a pick copies in.
    Served rather than duplicated client-side so the admin UI's per-row fill
    and the validator behind the PUT cannot drift."""
    return reasoning.presets_out()


# --- shared prompt presets -------------------------------------------------
# Rows with owner_uid IS NULL. Every statement here carries that predicate, so
# a user's own prompt id is 404 on this surface exactly as an unknown id is.


async def _preset_row(db: aiosqlite.Connection, prompt_id: str) -> aiosqlite.Row:
    cursor = await db.execute(
        "SELECT * FROM prompts WHERE id = ? AND owner_uid IS NULL", (prompt_id,)
    )
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="no such preset")
    return row


@router.get("/prompts")
async def list_presets(
    identity: AdminUser,
    db: DbConnection,
) -> list[dict[str, Any]]:
    """All shared presets, by name."""
    cursor = await db.execute(
        "SELECT id, owner_uid, name, body, updated_at FROM prompts WHERE owner_uid IS NULL"
        " ORDER BY name, created_at, id LIMIT ?",
        (PROMPTS_PER_OWNER_MAX,),
    )
    return [prompt_out(row) for row in await cursor.fetchall()]


@router.post("/prompts", status_code=201)
async def create_preset(
    body: PromptIn,
    identity: AdminUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Create a shared preset (``owner_uid`` NULL) → 201 PromptOut; 422 at
    ``PROMPTS_PER_OWNER_MAX`` presets (M3.5; counted and inserted in one
    statement, as routes.prompts does for a user's customs)."""
    prompt_id = uuid.uuid4().hex
    now = _now()
    cursor = await db.execute(
        """INSERT INTO prompts (id, owner_uid, name, body, created_at, updated_at)
           SELECT ?, NULL, ?, ?, ?, ?
           WHERE (SELECT COUNT(*) FROM prompts WHERE owner_uid IS NULL) < ?""",
        (prompt_id, body.name, body.body, now, now, PROMPTS_PER_OWNER_MAX),
    )
    if cursor.rowcount != 1:
        raise HTTPException(status_code=422, detail=f"at most {PROMPTS_PER_OWNER_MAX} presets")
    await db.commit()
    return prompt_out(await _preset_row(db, prompt_id))


@router.put("/prompts/{prompt_id}")
async def update_preset(
    prompt_id: str,
    body: PromptIn,
    identity: AdminUser,
    db: DbConnection,
) -> dict[str, Any]:
    """Replace a preset's name and body. Existing conversations keep the text
    they snapshotted at creation (a snapshot, not a reference). 404 for an
    unknown id and for a user-owned row alike."""
    cursor = await db.execute(
        "UPDATE prompts SET name = ?, body = ?, updated_at = ? WHERE id = ? AND owner_uid IS NULL",
        (body.name, body.body, _now(), prompt_id),
    )
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="no such preset")
    await db.commit()
    return prompt_out(await _preset_row(db, prompt_id))


@router.delete("/prompts/{prompt_id}", status_code=204)
async def delete_preset(
    prompt_id: str,
    identity: AdminUser,
    db: DbConnection,
) -> None:
    """Delete a preset; 404 for an unknown id and for a user-owned row alike."""
    cursor = await db.execute(
        "DELETE FROM prompts WHERE id = ? AND owner_uid IS NULL", (prompt_id,)
    )
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="no such preset")
    await db.commit()
