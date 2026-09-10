"""Model picker source: enabled models across endpoints, with live status."""

from typing import Any

from fastapi import APIRouter, Request

from bungalow import reasoning
from bungalow.availability import Listing, probe_listing
from bungalow.db import DbConnection
from bungalow.identity import CurrentUser

router = APIRouter(prefix="/api")


@router.get("/models")
async def list_picker_models(
    request: Request,
    identity: CurrentUser,
    db: DbConnection,
) -> list[dict[str, Any]]:
    """Models available to the new-conversation picker.

    Response: ``[{endpoint_id, endpoint_name, model, display_name, vision,
    live, reasoning: {shape, levels, default}}]`` — one entry per ENABLED
    model_settings row across all endpoints (``display_name`` falls back to
    the model id). ``live`` is observed on this request, one ``/v1/models``
    probe per endpoint (``availability.probe_listing``): ``true`` when the
    model's id appears in the listing, ``false`` when it does not or the
    listing failed DEFINITIVELY (a connect failure, a 4xx, a 503), and —
    M4 — ``null`` for every model of an endpoint whose listing was
    INCONCLUSIVE (the probe's own timeout, a 504, a 502): the client keeps
    each such model's last known state instead of hiding it. Never an
    error. ``reasoning`` is the row's config as the composer control
    needs it — the new-chat composer seeds its level from ``default``.
    Disabled models are invisible here.
    """
    cursor = await db.execute(
        "SELECT e.id AS endpoint_id, e.name AS endpoint_name, e.base_url, e.api_key,"
        " ms.id, ms.model, ms.display_name, ms.vision, ms.reasoning_shape,"
        " ms.reasoning_levels, ms.reasoning_default, ms.reasoning_fragments,"
        " ms.resend_reasoning"
        " FROM model_settings ms JOIN endpoints e ON e.id = ms.endpoint_id"
        " WHERE ms.enabled = 1"
        " ORDER BY e.created_at, e.id, ms.model"
    )
    rows = await cursor.fetchall()

    listings: dict[str, Listing] = {}
    result: list[dict[str, Any]] = []
    for row in rows:
        endpoint_id = row["endpoint_id"]
        if endpoint_id not in listings:
            listings[endpoint_id] = await probe_listing(
                {"base_url": row["base_url"], "api_key": row["api_key"]},
                client=request.app.state.http,
            )
        result.append(
            {
                "endpoint_id": endpoint_id,
                "endpoint_name": row["endpoint_name"],
                "model": row["model"],
                "display_name": row["display_name"] or row["model"],
                "vision": bool(row["vision"]),
                "live": listings[endpoint_id].live(row["model"]),
                "reasoning": reasoning.config_from_row(row).wire(),
            }
        )
    return result
