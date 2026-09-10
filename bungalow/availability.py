"""Observed availability of a pinned model — the tri-state mapping that
the availability route, the send gate, the picker and the wizard's
reachability step share, so ONE table decides what a failed ``/v1/models``
listing means.

Three answers, observed rather than assumed: ``True`` (listed), ``False``
with a DEFINITIVE reason, or ``None`` — INCONCLUSIVE — with the reason the
probe could not settle it. Only a definitive answer may change what a
client shows: since M3.5 the picker hides unavailable models, and a
transient timeout must not make a healthy model vanish (measured: a model
serving a long prefill outran a router's header timeout and read as "not
running"). The router this was measured against treats an established TCP
connection as proof the model is running — 503 means it never connected,
504 that it connected but sent no headers in time, 502 any other failure
after connecting — so 503 and every 4xx are definitive, 504 and 502 are
not, and Bungalow's own probe timeout (``upstream.PROBE_TIMEOUT_S``) splits
the same way by whether the host ever answered.
"""

from collections.abc import Mapping
from typing import Any, Literal, NamedTuple, get_args

import aiosqlite
import httpx
from fastapi import Request

from bungalow import upstream

AvailabilityReason = Literal["endpoint_unreachable", "model_not_listed", "model_disabled"]
InconclusiveReason = Literal["probe_timeout", "upstream_timeout", "upstream_error"]
Reason = AvailabilityReason | InconclusiveReason
# Derived from the Literal, never restated: a hand-copied duplicate would
# make the test that pins the vocabulary pin the copy instead.
INCONCLUSIVE_REASONS: frozenset[str] = frozenset(get_args(InconclusiveReason))


def classify_listing_failure(
    exc: upstream.UpstreamUnreachable | upstream.UpstreamRejected,
) -> tuple[bool | None, Reason]:
    """The table for a ``/v1/models`` probe that returned no listing — the
    exception ``upstream.list_models`` raised → ``(available, reason)``:

    - a connect failure, DNS failure, unparseable URL, or a timeout while
      CONNECTING (``UpstreamTimeout.connect``) → ``(False,
      "endpoint_unreachable")``: the host never answered;
    - a read/pool timeout on the probe → ``(None, "probe_timeout")``: the
      host was reached, so it is up but slow or busy;
    - HTTP 504 → ``(None, "upstream_timeout")`` and HTTP 502 → ``(None,
      "upstream_error")``: a router reached the model and lost it after
      connecting;
    - HTTP 503, every 4xx and any other status → ``(False,
      "endpoint_unreachable")``.
    """
    if isinstance(exc, upstream.UpstreamRejected):
        if exc.status == 504:
            return None, "upstream_timeout"
        if exc.status == 502:
            return None, "upstream_error"
        return False, "endpoint_unreachable"
    # UpstreamTimeout is an UpstreamUnreachable; only the reached-but-slow
    # half is inconclusive.
    if isinstance(exc, upstream.UpstreamTimeout) and not exc.connect:
        return None, "probe_timeout"
    return False, "endpoint_unreachable"


class Listing(NamedTuple):
    """One ``/v1/models`` probe's outcome. ``models`` is the set of listed
    ids when the endpoint answered (``available`` True, ``reason`` None —
    per-model presence is the caller's check); otherwise None, with the
    table's verdict: ``available`` False and a definitive reason, or None
    and an inconclusive one."""

    models: frozenset[str] | None
    available: bool | None
    reason: Reason | None

    def live(self, model: str) -> bool | None:
        """The picker's ``live`` for one model: whether it is listed, or the
        listing's verdict when there is none (None = inconclusive, so the
        client keeps the model's last known state)."""
        if self.models is None:
            return self.available
        return model in self.models


async def probe_listing(endpoint: Mapping[str, Any], *, client: httpx.AsyncClient) -> Listing:
    """Probe ``endpoint``'s ``/v1/models`` once (``upstream.list_models``,
    under ``PROBE_TIMEOUT_S``) and classify the outcome; raises nothing an
    endpoint can cause."""
    try:
        listed = await upstream.list_models(endpoint, client=client)
    except (upstream.UpstreamUnreachable, upstream.UpstreamRejected) as exc:
        available, reason = classify_listing_failure(exc)
        return Listing(None, available, reason)
    return Listing(frozenset(listed), True, None)


class Availability(NamedTuple):
    """``check_availability``'s answer: the tri-state ``available`` with its
    ``reason`` (None when available), plus the endpoint and settings rows
    the send path goes on to use (None where the check stopped short)."""

    available: bool | None
    reason: Reason | None
    endpoint: aiosqlite.Row | None
    settings: aiosqlite.Row | None

    def wire(self) -> dict[str, Any]:
        """The ``GET …/availability`` body: ``{available, reason}``."""
        return {"available": self.available, "reason": self.reason}


async def check_availability(
    request: Request,
    db: aiosqlite.Connection,
    conversation: aiosqlite.Row,
) -> Availability:
    """Observe the pinned model's availability now: ``(False,
    "model_disabled")`` when the settings row is missing or disabled —
    checked first, so a disabled model is never probed; else the listing
    verdict (``probe_listing``); else ``(False, "model_not_listed")`` when
    the endpoint answered without the model; else ``(True, None)``. The
    send gate refuses on False alone — an inconclusive probe lets the send
    proceed, since the request itself is the better probe."""
    cursor = await db.execute(
        "SELECT * FROM model_settings WHERE endpoint_id = ? AND model = ?",
        (conversation["endpoint_id"], conversation["model"]),
    )
    settings_row = await cursor.fetchone()
    if settings_row is None or not settings_row["enabled"]:
        return Availability(False, "model_disabled", None, settings_row)
    cursor = await db.execute(
        "SELECT * FROM endpoints WHERE id = ?", (conversation["endpoint_id"],)
    )
    endpoint = await cursor.fetchone()
    listing = await probe_listing(dict(endpoint), client=request.app.state.http)
    if listing.models is None:
        return Availability(listing.available, listing.reason, endpoint, settings_row)
    if conversation["model"] not in listing.models:
        return Availability(False, "model_not_listed", endpoint, settings_row)
    return Availability(True, None, endpoint, settings_row)
