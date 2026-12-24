"""Model picker source: enabled models across endpoints, with live status."""

import asyncio
from typing import Any

from fastapi import APIRouter, Request

from bungalow import attachments, reasoning
from bungalow.availability import Listing, activity, probe_listing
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
    tools, tool_pictures, tool_writes, picture_tokens, live, reasoning:
    {shape, levels, default}}]`` — one entry per ENABLED
    model_settings row across all endpoints (``display_name`` falls back to
    the model id). ``live`` is observed on this request, one ``/v1/models``
    probe per endpoint (``availability.probe_listing``): ``true`` when the
    model's id appears in the listing, ``false`` when it does not or the
    listing failed DEFINITIVELY (a connect failure, a 4xx, a 503), and —
    M4 — ``null`` for every model of an endpoint whose listing was
    INCONCLUSIVE (the probe's own timeout, a reset after connecting, a 504,
    a 502, or an EMPTY listing while Bungalow has its own request open on
    that endpoint or ended one within ``LISTED_NOTHING_TAIL_S`` —
    ``availability.EndpointActivity``): the client keeps each such model's
    last known state instead of hiding it. Never an
    error. ``reasoning`` is the row's config as the composer control
    needs it — the new-chat composer seeds its level from ``default``.
    ``tools``: a project chat on the model is offered the file tools (a
    Simple chat never is); ``tool_pictures``: such a chat is also offered
    ``view_file`` (the row's box, with tools and vision both on, as
    ``tools.pictures_offered``); ``tool_writes``: such a chat may also change
    the project's files — ``tools`` on an endpoint whose
    ``send_include_usage`` is on (``tools.writes_offered``: without usage a
    cut-off call can't be seen); ``picture_tokens``: what each picture
    counts for on it (``attachments.picture_cost``, never below the fixed
    estimate).
    Disabled models are invisible here.
    """
    cursor = await db.execute(
        "SELECT e.id AS endpoint_id, e.name AS endpoint_name, e.base_url, e.api_key,"
        " e.send_include_usage, ms.id, ms.model, ms.display_name, ms.vision, ms.tools,"
        " ms.tool_pictures,"
        " ms.picture_tokens, ms.reasoning_shape,"
        " ms.reasoning_levels, ms.reasoning_default, ms.reasoning_fragments,"
        " ms.resend_reasoning"
        " FROM model_settings ms JOIN endpoints e ON e.id = ms.endpoint_id"
        " WHERE ms.enabled = 1 AND e.removed_at IS NULL"
        " ORDER BY e.created_at, e.id, ms.model"
    )
    rows = await cursor.fetchall()

    # Asked side by side: a host that answers nothing costs its own probe's
    # time once, however many there are.
    asked = {
        row["endpoint_id"]: {"base_url": row["base_url"], "api_key": row["api_key"]} for row in rows
    }
    found = await asyncio.gather(
        *(probe_listing(endpoint, client=request.app.state.http) for endpoint in asked.values())
    )
    listings: dict[str, Listing] = {
        endpoint_id: activity.judge(request.app, endpoint_id, listing)
        for endpoint_id, listing in zip(asked, found, strict=True)
    }
    result: list[dict[str, Any]] = []
    for row in rows:
        endpoint_id = row["endpoint_id"]
        result.append(
            {
                "endpoint_id": endpoint_id,
                "endpoint_name": row["endpoint_name"],
                "model": row["model"],
                "display_name": row["display_name"] or row["model"],
                "vision": bool(row["vision"]),
                "tools": bool(row["tools"]),
                # As offered (tools.pictures_offered): never without both.
                "tool_pictures": bool(row["tools"] and row["tool_pictures"] and row["vision"]),
                # As offered (tools.writes_offered): never without usage.
                "tool_writes": bool(row["tools"] and row["send_include_usage"]),
                "picture_tokens": attachments.picture_cost(row),
                "live": listings[endpoint_id].live(row["model"]),
                "reasoning": reasoning.config_from_row(row).wire(),
            }
        )
    return result
