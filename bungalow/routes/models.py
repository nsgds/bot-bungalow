"""Model picker source: enabled models across endpoints, with live status."""

from typing import Any

from fastapi import APIRouter, Request

from bungalow import upstream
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
    live}]`` — one entry per ENABLED model_settings row across all endpoints
    (``display_name`` falls back to the model id). ``live`` is observed on this
    request via ``upstream.list_models``: a model is live iff its id appears in
    its endpoint's listing; an unreachable endpoint yields ``live=False`` for
    all its models, never an error (enabled-but-down models are shown greyed,
    not hidden). Disabled models are invisible here.
    """
    cursor = await db.execute(
        "SELECT e.id AS endpoint_id, e.name AS endpoint_name, e.base_url, e.api_key,"
        " ms.model, ms.display_name, ms.vision"
        " FROM model_settings ms JOIN endpoints e ON e.id = ms.endpoint_id"
        " WHERE ms.enabled = 1"
        " ORDER BY e.created_at, e.id, ms.model"
    )
    rows = await cursor.fetchall()

    # One sequential probe per endpoint; None marks an unreachable listing.
    listings: dict[str, set[str] | None] = {}
    result: list[dict[str, Any]] = []
    for row in rows:
        endpoint_id = row["endpoint_id"]
        if endpoint_id not in listings:
            try:
                listed = await upstream.list_models(
                    {"base_url": row["base_url"], "api_key": row["api_key"]},
                    client=request.app.state.http,
                )
                listings[endpoint_id] = set(listed)
            except (upstream.UpstreamUnreachable, upstream.UpstreamRejected):
                listings[endpoint_id] = None
        listing = listings[endpoint_id]
        result.append(
            {
                "endpoint_id": endpoint_id,
                "endpoint_name": row["endpoint_name"],
                "model": row["model"],
                "display_name": row["display_name"] or row["model"],
                "vision": bool(row["vision"]),
                "live": listing is not None and row["model"] in listing,
            }
        )
    return result
