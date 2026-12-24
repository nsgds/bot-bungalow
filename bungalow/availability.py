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

import time
from collections.abc import Callable, Mapping
from typing import Any, Literal, NamedTuple, get_args

import aiosqlite
import httpx
from fastapi import FastAPI

from bungalow import upstream
from bungalow.log import logger
from bungalow.streamhub import Generation, hub

AvailabilityReason = Literal[
    "endpoint_unreachable", "model_not_listed", "model_disabled", "endpoint_removed"
]
InconclusiveReason = Literal[
    "probe_timeout", "probe_interrupted", "upstream_timeout", "upstream_error", "listed_nothing"
]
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
    - a connection reset, a protocol error or a write error after
      connecting (``UpstreamInterrupted``) → ``(None, "probe_interrupted")``:
      the host answered, so it is there;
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
    if isinstance(exc, upstream.UpstreamInterrupted):
        return None, "probe_interrupted"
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


# How long after Bungalow's own last request on an endpoint ends an empty
# listing from it still reads as "busy": a cancelled prefill keeps the engine
# busy for a few seconds (measured ~5 s on a llama.cpp server behind a router
# that lists only what answers within its own short probe). Past it an empty
# listing is definitive again, so a really stopped endpoint hides within it.
LISTED_NOTHING_TAIL_S = 15.0


class EndpointActivity:
    """Bungalow's own requests per endpoint, as proof the endpoint is running.

    Some servers list NOTHING on ``/v1/models`` while busy with a prefill
    (their listing probes their engine with a short timeout). An empty
    listing is therefore inconclusive while Bungalow itself has a request
    open on that endpoint — a generation or compaction of any user (the
    stream hub), a wizard run or a context probe (``wizard_progress``) — and
    for ``LISTED_NOTHING_TAIL_S`` after the last one ended. Otherwise an
    empty listing stays definitive. Nothing persists: a restart forgets the
    tails, which errs toward hiding. In-process, like the hub: the tails
    live on this module-level object, while the wizard/probe half of
    ``ours`` reads the app's ``wizard_progress``."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._ended: dict[str, float] = {}
        self._verdicts: dict[str, str | None] = {}

    def reset(self) -> None:
        """Forget every tail and verdict (test isolation)."""
        self._ended.clear()
        self._verdicts.clear()

    def ended(self, endpoint_id: str | None) -> None:
        """A request of Bungalow's own on this endpoint has ended."""
        if endpoint_id:
            self._ended[endpoint_id] = self._clock()

    def on_idle(self, generation: Generation) -> None:
        """The hub's idle listener: a generation ended."""
        self.ended(generation.endpoint_id)

    def ours(self, app: FastAPI, endpoint_id: str) -> bool:
        """Whether Bungalow has a request open on the endpoint, or ended one
        within the tail."""
        if any(g.endpoint_id == endpoint_id for g in hub.generations()):
            return True
        if any(key[0] == endpoint_id for key in getattr(app.state, "wizard_progress", {})):
            return True
        ended = self._ended.get(endpoint_id)
        return ended is not None and self._clock() - ended < LISTED_NOTHING_TAIL_S

    def judge(self, app: FastAPI, endpoint_id: str, listing: "Listing") -> "Listing":
        """Apply the rule to one probe of the endpoint: an empty listing while
        ``ours`` becomes ``(None, "listed_nothing")``. A non-empty listing does
        NOT end the tail: a busy server's empty listings are intermittent, so
        one full listing after a Stop says nothing about the next. Logs
        changes of verdict, never every probe."""
        if listing.models is not None and not listing.models and self.ours(app, endpoint_id):
            listing = Listing(None, None, "listed_nothing")
        self._note(endpoint_id, listing)
        return listing

    def _note(self, endpoint_id: str, listing: "Listing") -> None:
        if listing.models is None:
            verdict: str | None = listing.reason
        else:
            verdict = None if listing.models else "listed_nothing_definitive"
        if self._verdicts.get(endpoint_id, None) != verdict:
            self._verdicts[endpoint_id] = verdict
            logger.info(
                "endpoint %s listing: %s", endpoint_id[:8], verdict or "listed"
            )


activity = EndpointActivity()
hub.listen(on_idle=activity.on_idle)


async def probe_listing(endpoint: Mapping[str, Any], *, client: httpx.AsyncClient) -> Listing:
    """Probe ``endpoint``'s ``/v1/models`` once (``upstream.list_models``,
    under ``PROBE_TIMEOUT_S``) and classify the outcome; raises nothing an
    endpoint can cause."""
    try:
        listed = await upstream.list_models(endpoint, client=client)
    except (upstream.UpstreamUnreachable, upstream.UpstreamRejected) as exc:
        available, reason = classify_listing_failure(exc)
        return Listing(None, available, reason)
    except Exception as exc:  # noqa: BLE001 — one endpoint's settings never cost the others
        logger.error("endpoint listing could not be asked for: %s", type(exc).__name__)
        return Listing(None, False, "endpoint_unreachable")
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
    app: FastAPI,
    db: aiosqlite.Connection,
    conversation: aiosqlite.Row,
) -> Availability:
    """Observe the pinned model's availability now: ``(False,
    "endpoint_removed")`` when its endpoint was removed (M16), then ``(False,
    "model_disabled")`` when the settings row is missing or disabled — both
    checked before any probe; else the listing
    verdict (``probe_listing``); else ``(False, "model_not_listed")`` when
    the endpoint answered without the model; else ``(True, None)``. The
    send gate refuses on False alone — an inconclusive probe lets the send
    proceed, since the request itself is the better probe."""
    cursor = await db.execute(
        "SELECT * FROM endpoints WHERE id = ?", (conversation["endpoint_id"],)
    )
    endpoint = await cursor.fetchone()
    if endpoint is None or endpoint["removed_at"] is not None:
        return Availability(False, "endpoint_removed", None, None)
    cursor = await db.execute(
        "SELECT * FROM model_settings WHERE endpoint_id = ? AND model = ?",
        (conversation["endpoint_id"], conversation["model"]),
    )
    settings_row = await cursor.fetchone()
    if settings_row is None or not settings_row["enabled"]:
        return Availability(False, "model_disabled", None, settings_row)
    listing = activity.judge(
        app, endpoint["id"], await probe_listing(dict(endpoint), client=app.state.http)
    )
    if listing.models is None:
        return Availability(listing.available, listing.reason, endpoint, settings_row)
    if conversation["model"] not in listing.models:
        return Availability(False, "model_not_listed", endpoint, settings_row)
    return Availability(True, None, endpoint, settings_row)
