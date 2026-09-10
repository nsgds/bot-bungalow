"""The admin configuration wizard: measures a model and PROPOSES its
settings row.

Seven steps, on an admin's click and scheduled by nothing else. Every request
is bounded (``REQUEST_TIMEOUT_S``) and every failure — transport, error
status, malformed body, a hung request, a bug inside a step — lands in the
report, so the route answers 200 whenever the endpoint row resolves (a
CancelledError, the admin's request going away, propagates). The wizard
never writes ``model_settings``: the route stores the result in
``wizard_runs`` and the admin confirms the proposal in the form. A run takes
minutes, so ``on_step`` publishes the steps as they land — the UI's progress
comes from there, not from the single response.

Result shape::

    {"ran_at": iso8601,
     "report": {"steps": [{"id": STEP_IDS[i], "status": Status, "detail": str,
                           "data": {...}}, ...],
                "endpoint_flags": [{"field", "configured", "measured", "detail"}]},
     "proposed": {"reasoning_shape", "reasoning_levels", "reasoning_default",
                  "reasoning_fragments", "resend_reasoning", "vision"} | None,
     "unmeasured": ["reasoning" | "resend_reasoning" | "vision", ...]}

Every measured condition runs twice (cold, then warm) and judgements use
the warm sample: the first request after a context change differs from the
repeat (KV-cache effects), so one sample misleads. A form's warm result is
one of ``absent`` (no reasoning), ``present``, ``saturated`` (reasoning cut
by the cap — counts as presence, never for an ordering), ``rejected`` (an
error status), ``timed out``, or ``error`` (a transport failure or a bug,
kept apart from ``rejected`` so a dead engine is not reported as a strict
one). The last three satisfy no predicate and are never proposed as
fragments; a cold one is final — the warm slot repeats it rather than
spending another bounded wait. Report entries carry lengths, statuses,
parameter names and scrubbed error lines, no model output; logs carry less
(endpoint id, model, per-step statuses, duration, request count).
"""

import asyncio
import base64
import functools
import io
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from PIL import Image

from bungalow import reasoning, upstream
from bungalow.availability import classify_listing_failure
from bungalow.log import logger
from bungalow.upstream import (
    UpstreamRejected,
    UpstreamTimeout,
    UpstreamUnreachable,
    list_models,
    probe_stream,
)

Status = Literal["pass", "fail", "info", "skipped", "inconclusive"]
Outcome = Literal["absent", "present", "saturated", "rejected", "timed out", "error"]
# Called with the steps FINISHED so far (id/status/detail, no evidence) each
# time one lands, so a caller can show progress during a run that takes
# minutes. Synchronous and best-effort: it must not be able to fail a run.
ProgressCallback = Callable[[list[dict[str, str]]], None]

# Contract order; the report lists exactly these, once each.
STEP_IDS: tuple[str, ...] = (
    "reachability",
    "cap",
    "usage",
    "shape",
    "vision",
    "replay",
    "context_length",
)
# Steps 3–6 send this cap under the honoured name — enough for a full trace
# on the measured models, small enough that a metered endpoint stays cheap.
WIZARD_OUTPUT_CAP = 1024
# Step 2's cap: the counting prompt cannot fit it, so an honoured name shows
# as finish_reason "length" — "accepted without error" proves nothing, both
# engine families ignore unknown keys.
CAP_PROBE_TOKENS = 10
# Per-request bound; a slow local model answers well inside it, a hung one
# reports "timed out" instead of holding the admin's request open.
REQUEST_TIMEOUT_S = 120.0
CAP_PARAMS: tuple[str, ...] = ("max_tokens", "max_completion_tokens")
DIAL_LEVELS: tuple[str, ...] = ("low", "medium", "high")
CAP_PROMPT = "Count from 1 to 100."
USAGE_PROMPT = "Say OK"
# The prompt the measured matrix used, so wizard numbers stay comparable; it
# keeps a dial's low level clear of the near-empty end where ordering is
# fragile.
SHAPE_PROMPT = "What is 47*89? Answer with just the number."
VISION_PROMPT = "In one word, what colour is this image?"
# Six DIFFERENT trivial questions: repetition alone shrinks traces.
REPLAY_PROMPTS: tuple[str, ...] = (
    "Name one colour.",
    "Name one fruit.",
    "Name one animal.",
    "Name one planet.",
    "Name one river.",
    "Name one metal.",
)
# Ordering and shrink margins: lengths vary between identical requests, so a
# bare "<" is noise; a 1.5× warm gap is what the measured dials cleared.
ORDERING_MARGIN = 1.5
SHRINK_MARGIN = 1.5
REPLAY_MIN_TURNS = 3
# 16 px images are silently dropped by some engines (no image tokens, a
# guessed answer); from 64 px up the colour is answered — 256 leaves margin.
IMAGE_SIZE = 256
VISION_COLOURS: tuple[tuple[str, tuple[int, int, int]], ...] = (
    ("red", (220, 20, 20)),
    ("blue", (20, 20, 220)),
)
# Step 4's forms, in matrix order: (a) plain, (b) switch off, (c) switch on,
# (d) the top-level effort levels — the catalogue presets' own fragments, so
# what the wizard measures is what a proposal sends (top-level effort: the
# kwargs placement was inert on one measured template while top-level
# switched it on).
FORMS: dict[str, dict[str, Any]] = {
    "plain": {},
    **reasoning.preset_values("switch_enable_thinking")["reasoning_fragments"],
    **reasoning.preset_values("dial_reasoning_effort")["reasoning_fragments"],
}
# A 1×1 PNG (68 bytes) as a data URL — the M3 probe's image, kept for callers
# that need the smallest valid image part; the vision step sends 256×256.
PNG_1X1_DATA_URL = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)
# Upstream error lines are already scrubbed and truncated by upstream.py
# (DETAIL_MAX_CHARS); this is the shorter bound a report row gets.
DETAIL_EXCERPT_CHARS = 120
# The endpoint's JSON is untrusted like any other upstream string: a report is
# persisted and re-served, so only these integer counts survive out of a
# ``usage`` object of any size or shape.
USAGE_KEYS: tuple[str, ...] = ("prompt_tokens", "completion_tokens", "total_tokens")


@dataclass(frozen=True, slots=True)
class Sample:
    """One bounded request's result. ``content``/``reasoning`` are held for
    the vision predicate and the replay history and never reported."""

    outcome: Outcome
    chars: int = 0
    finish_reason: str | None = None
    channel: str | None = None
    status: int | None = None
    detail: str = ""
    usage: Mapping[str, Any] | None = None
    content: str = ""
    reasoning: str = ""

    @property
    def accepted(self) -> bool:
        return self.outcome in ("absent", "present", "saturated")

    @property
    def present(self) -> bool:
        return self.outcome in ("present", "saturated")

    @property
    def saturated(self) -> bool:
        return self.outcome == "saturated"

    def report(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "chars": self.chars,
            "finish_reason": self.finish_reason,
            "channel": self.channel,
            "status": self.status,
            "detail": self.detail,
            "usage": usage_counts(self.usage),
        }


@dataclass(slots=True)
class Step:
    id: str
    status: Status
    detail: str
    data: dict[str, Any] = field(default_factory=dict)

    def out(self) -> dict[str, Any]:
        return {"id": self.id, "status": self.status, "detail": self.detail, "data": self.data}


def excerpt(text: object) -> str:
    """One line, capped at ``DETAIL_EXCERPT_CHARS`` — an upstream's error text
    goes into a report an admin reads, so it is collapsed and cut. Shared with
    ``bungalow.contextprobe`` so the two surfaces scrub alike."""
    line = " ".join(str(text).split())
    if len(line) > DETAIL_EXCERPT_CHARS:
        return line[: DETAIL_EXCERPT_CHARS - 1] + "…"
    return line


def _user(text: str) -> dict[str, Any]:
    return {"role": "user", "content": text}


def usage_counts(usage: Mapping[str, Any] | None) -> dict[str, int] | None:
    """The reportable part of an upstream ``usage`` object: ``USAGE_KEYS``
    with integer values, nothing else. The object is the endpoint's to
    shape, and the report is stored and re-served — an allowlist is what
    keeps a padded (or hostile) one from being echoed verbatim."""
    if usage is None:
        return None
    counts: dict[str, int] = {}
    for key in USAGE_KEYS:
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            counts[key] = value
    return counts


def completion_tokens(usage: Mapping[str, Any] | None) -> int | None:
    """``usage.completion_tokens`` when the endpoint volunteered it as an
    integer; None when it did not (the cap probe never asks for usage, so
    most engines return nothing)."""
    return (usage_counts(usage) or {}).get("completion_tokens")


@functools.cache
def image_data_url(rgb: tuple[int, int, int], size: int = IMAGE_SIZE) -> str:
    """A solid ``size``×``size`` PNG of ``rgb`` as an image_url data URL."""
    buffer = io.BytesIO()
    Image.new("RGB", (size, size), rgb).save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


def names_colour(text: str, colour: str) -> bool:
    """The vision predicate: ``colour`` appears as a whole word of ``text``,
    case-insensitively, punctuation ignored ("Red." counts, "reddish" not)."""
    return colour.lower() in re.findall(r"[a-z]+", text.lower())


# --- classification (pure) ------------------------------------------------------

Matrix = Mapping[str, tuple[Sample, Sample]]


def _gradient(matrix: Matrix) -> dict[str, Any] | None:
    """The low/high effort lengths when both are present and unsaturated —
    recorded for the report whichever shape wins."""
    low, high = matrix["low"][1], matrix["high"][1]
    if not (low.outcome == "present" and high.outcome == "present"):
        return None
    return {
        "low": low.chars,
        "high": high.chars,
        "ordered": low.chars < high.chars and high.chars >= ORDERING_MARGIN * low.chars,
    }


def _rejected_forms(matrix: Matrix) -> list[str]:
    return [form for form in FORMS if not matrix[form][1].accepted]


def classify_matrix(
    matrix: Matrix, retry: Mapping[str, tuple[Sample, Sample]] | None = None
) -> dict[str, Any]:
    """The ORDERED shape classification over the step-4 matrix (form →
    (cold, warm)); first match wins:

    1. plain absent on both repeats and no accepted form present → ``none``,
       *No reasoning*;
    2. switch-off absent on both repeats while plain, switch-on or any
       effort level is present → ``switch`` (a measured off wins even when
       the effort levels show a gradient, which is recorded, not exposed);
       ON is switch-on when present, else the first unsaturated present
       effort level (any present one failing that), else the plain request
       — the template reasons by default; the default is ``on`` when plain
       reasoned;
    3. every accepted form present and low < high on both repeats with warm
       high ≥ ``ORDERING_MARGIN`` × warm low → ``dial`` over the accepted
       levels, default the level nearest the plain request's length. When
       either level of the pair saturated the result asks for a retry
       (``needs_retry``); ``retry`` supplies the double-cap pair, and a
       saturation surviving it is an inconclusive ordering that still
       proposes ``dial`` with the highest non-saturated level as default;
    4. every accepted form present, no ordering → ``none``, *Always on*;
    5. otherwise ``unclassified`` — no reasoning proposal.

    A plain request that was not accepted on both repeats is
    ``inconclusive`` (no reasoning proposal either). Returns ``{"rule",
    "shape", "preset", "struct", "ordering", "needs_retry", "gradient",
    "rejected", "detail"}``; ``struct`` is None without a proposal.
    """
    plain_cold, plain_warm = matrix["plain"]
    rejected = _rejected_forms(matrix)
    result: dict[str, Any] = {
        "rule": None,
        "shape": None,
        "preset": None,
        "struct": None,
        "ordering": None,
        "needs_retry": False,
        "gradient": _gradient(matrix),
        "rejected": rejected,
        "detail": "",
    }
    note = f"; rejected or failed forms: {', '.join(rejected)}" if rejected else ""
    if not (plain_cold.accepted and plain_warm.accepted):
        result["shape"] = "inconclusive"
        result["detail"] = (
            f"inconclusive: the plain request was {plain_warm.outcome} ({plain_warm.detail}) — "
            "no reasoning fields proposed; step 5 ran with a plain request and step 6 was skipped"
        )
        return result
    accepted = {form for form in FORMS if form != "plain" and matrix[form][1].accepted}
    present = {form for form in accepted if matrix[form][1].present}

    def absent_both(form: str) -> bool:
        return matrix[form][0].outcome == "absent" and matrix[form][1].outcome == "absent"

    if absent_both("plain") and not present:
        result.update(
            rule=1, shape="none", preset="no_reasoning", struct=_preset("no_reasoning")
        )
        result["detail"] = (
            "no reasoning observed: the plain request produced none on both repeats and no "
            f"accepted form did either{note}"
        )
        return result
    if "off" in accepted and absent_both("off") and (plain_warm.present or present - {"off"}):
        if "on" in present:
            on_form = "on"
        else:
            unsaturated = [lvl for lvl in DIAL_LEVELS if matrix[lvl][1].outcome == "present"]
            any_present = [lvl for lvl in DIAL_LEVELS if lvl in present]
            on_form = (unsaturated or any_present or ["plain"])[0]
        default = "on" if plain_warm.present else "off"
        struct = _preset("switch_enable_thinking")
        struct["reasoning_default"] = default
        struct["reasoning_fragments"]["on"] = dict(FORMS[on_form])
        gradient = result["gradient"]
        gradient_note = (
            f"; effort levels low={gradient['low']} high={gradient['high']} chars — a gradient "
            "recorded, not exposed: a measured off wins"
            if gradient and gradient["ordered"]
            else ""
        )
        result.update(rule=2, shape="switch", preset="switch_enable_thinking", struct=struct)
        result["detail"] = (
            "switch: enable_thinking=false yields no reasoning on both repeats while the "
            f"{'plain request' if on_form == 'plain' else on_form + ' form'} reasons "
            f"({matrix[on_form][1].chars} chars warm); default {default} — the plain request "
            f"{'reasoned' if plain_warm.present else 'did not reason'}{gradient_note}{note}"
        )
        return result
    if plain_warm.present and present == accepted:
        levels = [lvl for lvl in DIAL_LEVELS if lvl in accepted]
        if "low" in accepted and "high" in accepted:
            pair = retry if retry is not None else {lvl: matrix[lvl] for lvl in ("low", "high")}
            low_cold, low_warm = pair["low"]
            high_cold, high_warm = pair["high"]
            saturated = any(s.saturated for s in (low_cold, low_warm, high_cold, high_warm))
            if saturated and retry is None:
                result["needs_retry"] = True
                return result
            warm = {lvl: (pair[lvl][1] if lvl in pair else matrix[lvl][1]) for lvl in levels}
            dial = _preset("dial_reasoning_effort")
            dial["reasoning_levels"] = levels
            dial["reasoning_fragments"] = {lvl: dict(FORMS[lvl]) for lvl in levels}
            lengths = ", ".join(f"{lvl}={warm[lvl].chars}" for lvl in levels)
            if saturated:
                unsaturated = [lvl for lvl in levels if not warm[lvl].saturated]
                default = unsaturated[-1] if unsaturated else levels[0]
                struct = {**dial, "reasoning_default": default}
                result.update(
                    rule=3,
                    shape="dial",
                    preset="dial_reasoning_effort",
                    struct=struct,
                    ordering="inconclusive",
                )
                result["detail"] = (
                    "dial, unconfirmed (saturated): an effort level still hit the cap at double "
                    f"the wizard cap, so the ordering is inconclusive; default {default} (the "
                    f"highest non-saturated level) — confirm by hand; chars {lengths}{note}"
                )
                return result
            ordered = (
                low_cold.chars < high_cold.chars
                and low_warm.chars < high_warm.chars
                and high_warm.chars >= ORDERING_MARGIN * low_warm.chars
            )
            if ordered:
                default = min(
                    levels,
                    key=lambda lvl: (abs(warm[lvl].chars - plain_warm.chars), levels.index(lvl)),
                )
                struct = {**dial, "reasoning_default": default}
                result.update(
                    rule=3,
                    shape="dial",
                    preset="dial_reasoning_effort",
                    struct=struct,
                    ordering="ordered",
                )
                result["detail"] = (
                    f"dial: reasoning_effort low < high on both repeats (warm {low_warm.chars} vs "
                    f"{high_warm.chars}, ≥ {ORDERING_MARGIN}×); default {default}, nearest the "
                    f"plain request's {plain_warm.chars} chars; levels {lengths}{note}"
                )
                return result
            result["ordering"] = "unordered"
        result.update(rule=4, shape="none", preset="always_on", struct=_preset("always_on"))
        lengths = ", ".join(f"{lvl}={matrix[lvl][1].chars}" for lvl in levels)
        result["detail"] = (
            "always on: every accepted form reasons and the effort levels show no ordering"
            f"{f' ({lengths} chars)' if levels else ''} — no off form exists{note}"
        )
        return result
    result["shape"] = "unclassified"
    result["rule"] = 5
    summary = ", ".join(f"{form}={matrix[form][1].outcome}" for form in FORMS)
    result["detail"] = (
        f"unclassified: the matrix matches no rule ({summary}) — pick a preset or fill the "
        f"form by hand; no reasoning fields proposed{note}"
    )
    return result


def _preset(preset_id: str) -> dict[str, Any]:
    return reasoning.preset_values(preset_id)


def carried_struct(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """The five reasoning fields to carry when the shape could not be
    measured: the existing row's (as wire values), or Always on — what an
    omitted struct means — for a row-less model."""
    if row is None:
        return _preset("always_on")
    return reasoning.config_from_row(row).values()


def _vision_fragment(struct: Mapping[str, Any] | None) -> dict[str, Any]:
    """The fragment the vision step rides: a switch's off, a dial's lowest
    level, a none's single fragment; plain without a measured shape (never
    an existing row's, and never a bare reasoning_effort, which switches
    some templates on)."""
    if struct is None:
        return {}
    fragments = struct["reasoning_fragments"]
    if struct["reasoning_shape"] == "switch":
        return dict(fragments["off"])
    return dict(fragments[struct["reasoning_levels"][0]])


def _replay_fragment(struct: Mapping[str, Any]) -> dict[str, Any] | None:
    """The fragment the replay series ride: a switch's on, a dial's default
    level, ``{}`` for Always on; None for No reasoning (nothing to replay)."""
    fragments = struct["reasoning_fragments"]
    if struct["reasoning_shape"] == "switch":
        return dict(fragments["on"])
    if struct["reasoning_shape"] == "none" and struct["reasoning_levels"] == ["off"]:
        return None
    return dict(fragments[struct["reasoning_default"]])


def replay_verdict(
    c_series: Sequence[int],
    r_series: Sequence[int],
    c_saturated: Sequence[bool],
    r_saturated: Sequence[bool],
) -> str:
    """The replay decision over warm series C (content-only history) and R
    (every prior trace replayed), turn by turn over turns 2–6 — turn 1's
    request is identical in both. ``not measurable`` when turn 1 of either
    is 0; ``dies`` when C is 0 while R is > 0 on at least
    ``REPLAY_MIN_TURNS`` turns (propose replay); ``shrinks`` when C ≥
    ``SHRINK_MARGIN`` × R on at least that many turns, counting only turns
    where neither sample saturated and C is non-zero (replay is harmful —
    a bare R < C fires on an inert model's noise); else ``no effect``.
    Never compares within R alone: a replaying model's traces legitimately
    decay over a conversation."""
    if not c_series or not r_series or c_series[0] == 0 or r_series[0] == 0:
        return "not measurable"
    turns = range(1, min(len(c_series), len(r_series)))
    dies = sum(1 for t in turns if c_series[t] == 0 and r_series[t] > 0)
    if dies >= REPLAY_MIN_TURNS:
        return "dies"
    shrinks = sum(
        1
        for t in turns
        if not c_saturated[t]
        and not r_saturated[t]
        and c_series[t] > 0
        and c_series[t] >= SHRINK_MARGIN * r_series[t]
    )
    if shrinks >= REPLAY_MIN_TURNS:
        return "shrinks"
    return "no effect"


# --- the run ---------------------------------------------------------------------


class _Run:
    def __init__(
        self,
        endpoint: Mapping[str, Any],
        model: str,
        existing: Mapping[str, Any] | None,
        client: httpx.AsyncClient,
        timeout_s: float,
        on_step: ProgressCallback | None = None,
    ) -> None:
        self.endpoint = dict(endpoint)
        self.model = model
        self.existing = dict(existing) if existing is not None else None
        # Only ``model`` reaches the wire (the cap is explicit, the level
        # None); the rest keeps upstream.py's row contract for a row-less
        # model.
        self.model_settings: dict[str, Any] = self.existing or {
            "model": model,
            "context_length": 8192,
            "max_output_tokens": 2048,
            **reasoning.ALWAYS_ON.columns(),
        }
        self.client = client
        self.timeout_s = timeout_s
        self.on_step = on_step
        self.cap_param = str(self.endpoint.get("output_cap_param") or "max_tokens")
        self.steps: dict[str, Step] = {}
        self.flags: list[dict[str, Any]] = []
        self.unmeasured: set[str] = set()
        self.requests = 0

    # -- one bounded request ------------------------------------------------------

    async def _call(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        extra_body: Mapping[str, Any] | None = None,
        output_cap: int = WIZARD_OUTPUT_CAP,
        include_usage: bool = False,
        cap_param: str | None = None,
    ) -> Sample:
        endpoint = {**self.endpoint, "output_cap_param": cap_param or self.cap_param}
        self.requests += 1
        try:
            result = await asyncio.wait_for(
                probe_stream(
                    endpoint,
                    self.model_settings,
                    messages,
                    client=self.client,
                    reasoning_level=None,
                    output_cap=output_cap,
                    include_usage=include_usage,
                    extra_body=extra_body or None,
                ),
                self.timeout_s,
            )
        except TimeoutError:
            return Sample("timed out", detail=f"timed out after {self.timeout_s:g} s")
        except UpstreamTimeout as exc:
            return Sample("timed out", detail=f"timed out: {excerpt(exc)}")
        except UpstreamRejected as exc:
            return Sample(
                "rejected", status=exc.status, detail=f"HTTP {exc.status} — {excerpt(exc.detail)}"
            )
        except UpstreamUnreachable as exc:
            return Sample("error", detail=f"unreachable: {excerpt(exc)}")
        except Exception as exc:  # noqa: BLE001 — a wizard bug must not 500 the admin route
            logger.warning("wizard request raised %s", type(exc).__name__)
            return Sample("error", detail=f"unexpected error: {type(exc).__name__}")
        trace = result["reasoning"] or ""
        # The endpoint chooses this string; bound it here so every report
        # field and detail line built from it is bounded too.
        finish = excerpt(result["finish_reason"])
        outcome: Outcome = (
            "saturated" if finish == "length" and trace else "present" if trace else "absent"
        )
        return Sample(
            outcome,
            chars=len(trace),
            finish_reason=finish,
            channel=result["reasoning_source"],
            usage=result["usage"],
            content=result["content"],
            reasoning=trace,
        )

    async def _twice(
        self, messages: Sequence[Mapping[str, Any]], **kwargs: Any
    ) -> tuple[Sample, Sample]:
        cold = await self._call(messages, **kwargs)
        if not cold.accepted:
            return cold, cold
        return cold, await self._call(messages, **kwargs)

    # -- steps --------------------------------------------------------------------

    async def _reachability(self) -> bool:
        """Step 1. A listing that could not be had is ``fail`` when the
        failure is definitive and — M4 — ``inconclusive`` when it is not
        (``availability.classify_listing_failure``: the probe's own timeout
        on a host that answered, this run's bound, a router's 504 or 502):
        the model may well be up and busy, so the report must not read as a
        dead model. Either way the run stops here — there is nothing to
        measure — and stores report only."""
        self.requests += 1
        nothing = " — no listing, nothing to measure; the run stops here (report only)"
        try:
            listed = await asyncio.wait_for(
                list_models(self.endpoint, client=self.client), self.timeout_s
            )
        except TimeoutError:
            self.steps["reachability"] = Step(
                "reachability",
                "inconclusive",
                f"/v1/models did not answer within {self.timeout_s:g} s — inconclusive: the "
                f"endpoint may be up but busy{nothing}",
            )
            return False
        except (UpstreamUnreachable, UpstreamRejected) as exc:
            available, reason = classify_listing_failure(exc)
            if available is None:
                if reason == "probe_timeout":
                    # The module attribute, not an imported name: the detail
                    # must name the bound list_models actually ran under.
                    detail = (
                        "/v1/models was reached but did not answer within "
                        f"{upstream.PROBE_TIMEOUT_S:g} s — inconclusive: the endpoint is up but "
                        f"slow or busy{nothing}"
                    )
                else:
                    assert isinstance(exc, UpstreamRejected)
                    detail = (
                        f"/v1/models answered HTTP {exc.status} ({excerpt(exc.detail)}) — "
                        f"inconclusive: the endpoint connected to the model but "
                        f"{'it did not answer in time' if exc.status == 504 else 'it failed'}"
                        f"{nothing}"
                    )
                self.steps["reachability"] = Step("reachability", "inconclusive", detail)
                return False
            if isinstance(exc, UpstreamRejected):
                detail = f"/v1/models answered HTTP {exc.status}: {excerpt(exc.detail)}{nothing}"
            else:
                detail = f"endpoint unreachable: {excerpt(exc)}"
            self.steps["reachability"] = Step("reachability", "fail", detail)
            return False
        data = {"listed": len(listed)}
        if self.model not in listed:
            self.steps["reachability"] = Step(
                "reachability",
                "fail",
                f"reachable, but /v1/models does not list this model ({len(listed)} listed) — "
                "users see it as unavailable, and there is nothing to measure",
                data,
            )
            return False
        self.steps["reachability"] = Step(
            "reachability", "pass", f"/v1/models lists this model ({len(listed)} listed)", data
        )
        return True

    async def _cap(self) -> str | None:
        results: dict[str, dict[str, Any]] = {}
        honoured: list[str] = []
        for name in CAP_PARAMS:
            sample = await self._call(
                [_user(CAP_PROMPT)], output_cap=CAP_PROBE_TOKENS, cap_param=name
            )
            counted = completion_tokens(sample.usage)
            demoted = ""
            if not sample.accepted:
                verdict = sample.outcome
            elif sample.finish_reason != "length":
                verdict = "ignored"
            elif counted is not None and counted != CAP_PROBE_TOKENS:
                # A "length" finish alone can be the engine's own ceiling or a
                # stop-sequence quirk; when it volunteers a token count, that
                # count decides. The probe does not ask for usage, so most
                # engines report none and the finish_reason stands alone.
                verdict = "ignored"
                demoted = (
                    f"cut at {counted} completion tokens, not the {CAP_PROBE_TOKENS} asked for"
                )
            else:
                verdict = "honoured"
                honoured.append(name)
            results[name] = {"verdict": verdict, **sample.report()}
            if demoted:
                results[name]["detail"] = demoted
        configured = self.cap_param
        summary = "; ".join(
            f"{name} {r['verdict']}"
            + (f" (finish_reason={r['finish_reason']})" if r["finish_reason"] else "")
            + (f": {r['detail']}" if r["detail"] else "")
            for name, r in results.items()
        )
        if not honoured:
            self.steps["cap"] = Step(
                "cap",
                "fail",
                f"no cap parameter name was honoured under a {CAP_PROBE_TOKENS}-token cap — "
                f"{summary}; the wizard stops here (report only)",
                {"honoured": None, "results": results},
            )
            return None
        chosen = configured if configured in honoured else honoured[0]
        if configured not in honoured:
            # output_cap_param is free text on the endpoint row, so the
            # configured name need not be one of the two the wizard probes —
            # look the verdict up, never index it.
            verdict = results.get(configured, {}).get("verdict", "not a name the wizard probes")
            self.flags.append(
                {
                    "field": "output_cap_param",
                    "configured": configured,
                    "measured": chosen,
                    "detail": (
                        f"the endpoint's output_cap_param={configured} was {verdict}; {chosen} "
                        "is honoured — fix it in the endpoint form (every send uses the "
                        "configured name)"
                    ),
                }
            )
        self.cap_param = chosen
        self.steps["cap"] = Step(
            "cap",
            "pass",
            f"{chosen} honoured (finish_reason=length at {CAP_PROBE_TOKENS} tokens) — {summary}",
            {"honoured": chosen, "results": results},
        )
        return chosen

    async def _usage(self) -> None:
        cold, warm = await self._twice([_user(USAGE_PROMPT)], include_usage=True)
        configured = bool(self.endpoint.get("send_include_usage", True))
        data: dict[str, Any] = {
            "cold": cold.report(),
            "warm": warm.report(),
            "usage_arrived": None,
            "send_include_usage": configured,
        }
        if not warm.accepted:
            self.steps["usage"] = Step(
                "usage",
                "fail",
                f"streamed request with stream_options.include_usage {warm.outcome}: "
                f"{warm.detail}",
                data,
            )
            return
        arrived = warm.usage is not None
        data["usage_arrived"] = arrived
        if arrived:
            detail = "streamed; usage arrived with stream_options.include_usage"
        else:
            detail = (
                "streamed; usage did not arrive despite stream_options.include_usage — "
                "token counts will be estimated"
            )
        if arrived != configured:
            self.flags.append(
                {
                    "field": "send_include_usage",
                    "configured": configured,
                    "measured": arrived,
                    "detail": (
                        "usage arrives with stream_options.include_usage but send_include_usage "
                        "is off for this endpoint — turn it on in the endpoint form"
                        if arrived
                        else "send_include_usage is on but usage never arrived — the endpoint "
                        "ignores stream_options; turn it off if it rejects the option"
                    ),
                }
            )
        self.steps["usage"] = Step("usage", "pass" if arrived else "info", detail, data)

    async def _shape(self) -> tuple[dict[str, Any], bool]:
        """→ ``(struct, measured)``: the five-field struct to propose (the
        existing row's — or Always on for a row-less model — carried when
        the step could not classify, with ``reasoning`` listed as
        unmeasured) and whether it was measured."""
        matrix: dict[str, tuple[Sample, Sample]] = {}
        for form, fragment in FORMS.items():
            matrix[form] = await self._twice([_user(SHAPE_PROMPT)], extra_body=fragment)
        classification = classify_matrix(matrix)
        retry: dict[str, tuple[Sample, Sample]] | None = None
        if classification["needs_retry"]:
            retry = {}
            for level in ("low", "high"):
                retry[level] = await self._twice(
                    [_user(SHAPE_PROMPT)],
                    extra_body=FORMS[level],
                    output_cap=2 * WIZARD_OUTPUT_CAP,
                )
            classification = classify_matrix(matrix, retry)
        channel = next(
            (
                sample.channel
                for form in FORMS
                for sample in matrix[form]
                if sample.present and sample.channel
            ),
            None,
        )
        data: dict[str, Any] = {
            "matrix": {
                form: {
                    "fragment": FORMS[form],
                    "cold": cold.report(),
                    "warm": warm.report(),
                    "outcome": warm.outcome,
                }
                for form, (cold, warm) in matrix.items()
            },
            "retry": (
                {
                    level: {
                        "cap": 2 * WIZARD_OUTPUT_CAP,
                        "cold": cold.report(),
                        "warm": warm.report(),
                        "outcome": warm.outcome,
                    }
                    for level, (cold, warm) in retry.items()
                }
                if retry is not None
                else None
            ),
            "classification": {
                key: classification[key]
                for key in ("rule", "shape", "preset", "ordering", "gradient", "rejected")
            },
            "channel": channel,
        }
        struct = classification["struct"]
        arrival = "inline (<think>)" if channel == "inline" else "in a field"
        channel_note = f"; reasoning arrives {arrival}"
        if struct is None:
            self.unmeasured.add("reasoning")
            carried = carried_struct(self.existing)
            data["carried"] = carried
            self.steps["shape"] = Step(
                "shape",
                "inconclusive",
                classification["detail"]
                + (
                    "; the existing row's reasoning fields are carried into the proposal unchanged"
                    if self.existing is not None
                    else "; the proposal carries the Always-on values, unmeasured"
                ),
                data,
            )
            return carried, False
        self.steps["shape"] = Step(
            "shape", "pass", classification["detail"] + (channel_note if channel else ""), data
        )
        return struct, True

    async def _vision(self, struct: Mapping[str, Any] | None) -> bool:
        fragment = _vision_fragment(struct)
        data: dict[str, Any] = {"fragment": fragment, "images": {}}
        seen_all = True
        failed: tuple[str, Sample] | None = None
        for colour, rgb in VISION_COLOURS:
            messages = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": VISION_PROMPT},
                        {"type": "image_url", "image_url": {"url": image_data_url(rgb)}},
                    ],
                }
            ]
            cold, warm = await self._twice(messages, extra_body=fragment)
            seen = warm.accepted and names_colour(warm.content, colour)
            data["images"][colour] = {"cold": cold.report(), "warm": warm.report(), "seen": seen}
            seen_all = seen_all and seen
            if not warm.accepted:
                failed = (colour, warm)
                break
        if failed is not None:
            colour, sample = failed
            if sample.outcome == "rejected":
                detail = f"image content part rejected ({colour}): {sample.detail}"
            else:
                detail = f"image request ({colour}) {sample.outcome}: {sample.detail} — unmeasured"
                self.unmeasured.add("vision")
            self.steps["vision"] = Step("vision", "fail", detail, data)
            return False
        size = f"{IMAGE_SIZE}×{IMAGE_SIZE}"
        if seen_all:
            self.steps["vision"] = Step(
                "vision", "pass", f"both {size} images answered with their colour", data
            )
            return True
        answered = ", ".join(
            f"{colour} {'seen' if entry['seen'] else 'not named'}"
            for colour, entry in data["images"].items()
        )
        self.steps["vision"] = Step(
            "vision",
            "info",
            f"the {size} images were accepted but not both colours were named ({answered}) — "
            "the model does not see them; vision proposed off",
            data,
        )
        return False

    async def _replay(self, struct: Mapping[str, Any] | None) -> bool:
        if struct is None:
            self.unmeasured.add("resend_reasoning")
            carried = bool(self.existing["resend_reasoning"]) if self.existing else False
            self.steps["replay"] = Step(
                "replay",
                "skipped",
                "no reasoning shape was measured — replay not tested"
                + ("; the existing row's resend_reasoning is carried" if self.existing else ""),
            )
            return carried
        fragment = _replay_fragment(struct)
        if fragment is None:
            self.steps["replay"] = Step("replay", "skipped", "no reasoning observed")
            return False

        async def series(replay: bool) -> list[Sample]:
            history: list[dict[str, Any]] = []
            out: list[Sample] = []
            for prompt in REPLAY_PROMPTS:
                sample = await self._call([*history, _user(prompt)], extra_body=fragment)
                out.append(sample)
                if not sample.accepted:
                    break
                history.append(_user(prompt))
                assistant: dict[str, Any] = {"role": "assistant", "content": sample.content}
                if replay and sample.reasoning:
                    assistant["reasoning_content"] = sample.reasoning
                history.append(assistant)
            return out

        runs = {
            "C": (await series(False), await series(False)),
            "R": (await series(True), await series(True)),
        }
        data: dict[str, Any] = {
            "fragment": fragment,
            "C": [s.chars for s in runs["C"][1]],
            "R": [s.chars for s in runs["R"][1]],
            "cold": {name: [s.chars for s in cold] for name, (cold, _) in runs.items()},
            "saturated": {name: [s.saturated for s in warm] for name, (_, warm) in runs.items()},
            "verdict": None,
        }
        for name, (cold, warm) in runs.items():
            for label, samples in (("cold", cold), ("warm", warm)):
                bad = next((s for s in samples if not s.accepted), None)
                if bad is not None:
                    turn = samples.index(bad) + 1
                    self.unmeasured.add("resend_reasoning")
                    data["verdict"] = "not measurable"
                    self.steps["replay"] = Step(
                        "replay",
                        "inconclusive",
                        f"replay not measurable: turn {turn} of series {name} ({label}) "
                        f"{bad.outcome}: {bad.detail}; resend_reasoning proposed off, unmeasured",
                        data,
                    )
                    return False
        verdict = replay_verdict(
            data["C"], data["R"], data["saturated"]["C"], data["saturated"]["R"]
        )
        data["verdict"] = verdict
        if verdict == "not measurable":
            self.unmeasured.add("resend_reasoning")
            self.steps["replay"] = Step(
                "replay",
                "inconclusive",
                "replay not measurable: turn 1 produced no reasoning in one series; "
                "resend_reasoning proposed off, unmeasured",
                data,
            )
            return False
        if verdict == "dies":
            self.steps["replay"] = Step(
                "replay",
                "pass",
                "replay required: with content-only history the model stops reasoning from turn "
                "2 while replayed traces keep it alive — resend_reasoning proposed on",
                data,
            )
            return True
        if verdict == "shrinks":
            self.steps["replay"] = Step(
                "replay",
                "pass",
                f"replay harmful: replayed traces shrink to under 1/{SHRINK_MARGIN:g} of the "
                f"content-only ones on at least {REPLAY_MIN_TURNS} of turns 2–6 — "
                "resend_reasoning proposed off",
                data,
            )
            return False
        self.steps["replay"] = Step(
            "replay",
            "pass",
            "replay has no effect: the series stay within noise of each other — "
            "resend_reasoning proposed off",
            data,
        )
        return False

    def _context_length(self) -> None:
        if self.existing is None:
            self.steps["context_length"] = Step(
                "context_length",
                "info",
                "not yet asserted: no settings row — enter context_length in the form (a claim "
                "no step can test without a full-window send)",
                {"context_length": None, "max_output_tokens": None, "room": None},
            )
            return
        # The send path refuses a turn once history exceeds context_length
        # minus the cap and the clamp margin, so that budget is what an
        # admin needs to see.
        context_length = int(self.existing["context_length"])
        cap = int(self.existing["max_output_tokens"])
        room = context_length - cap - upstream.CLAMP_MARGIN_TOKENS
        budget = (
            f"{room} tokens left for the conversation after max_output_tokens={cap} plus the "
            f"{upstream.CLAMP_MARGIN_TOKENS}-token clamp margin"
            if room > 0
            else f"no room for a conversation: max_output_tokens={cap} is not below it, so "
            "every send is refused (422) — lower the cap"
        )
        self.steps["context_length"] = Step(
            "context_length",
            "info",
            f"asserted, not tested: {context_length} tokens (admin-entered; verifying it would "
            f"take a full-window send); {budget}",
            {"context_length": context_length, "max_output_tokens": cap, "room": room},
        )

    # -- the whole ----------------------------------------------------------------

    def _progress(self) -> None:
        """Publish the steps finished so far. Best-effort by construction: a
        broken progress sink must not change what the run measures."""
        if self.on_step is None:
            return
        try:
            self.on_step(
                [
                    {
                        "id": sid,
                        "status": self.steps[sid].status,
                        "detail": self.steps[sid].detail,
                    }
                    for sid in STEP_IDS
                    if sid in self.steps
                ]
            )
        except Exception as exc:  # noqa: BLE001 — progress is never load-bearing
            logger.warning("wizard progress sink raised %s", type(exc).__name__)

    def _step_bug(self, exc: BaseException, step_id: str | None = None) -> None:
        """A bug inside a step lands in the report like any other failure —
        the promise this module makes — so the route still answers 200 and
        still stores the run. The step marked is the one that was running
        (the first with no entry yet); the rest stay skipped."""
        logger.warning("wizard step raised %s", type(exc).__name__)
        failed = step_id or next((sid for sid in STEP_IDS if sid not in self.steps), STEP_IDS[0])
        self.steps[failed] = Step(
            failed,
            "inconclusive",
            f"the wizard hit an internal error here ({type(exc).__name__}); the steps after it "
            "were not attempted and nothing is proposed from it",
        )

    async def run(self) -> dict[str, Any]:
        started = time.monotonic()
        proposed: dict[str, Any] | None = None
        try:
            reachable = await self._reachability()
            self._progress()
            if reachable and await self._cap() is not None:
                self._progress()
                await self._usage()
                self._progress()
                struct, measured = await self._shape()
                self._progress()
                vision = await self._vision(struct if measured else None)
                self._progress()
                resend = await self._replay(struct if measured else None)
                self._progress()
                proposed = {**struct, "resend_reasoning": resend, "vision": vision}
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a wizard bug must not 500 the admin route
            self._step_bug(exc)
        try:
            self._context_length()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — an unreadable row must not lose the report
            self._step_bug(exc, "context_length")
        # The last measured step reached; context_length is reported whatever
        # happened before it, so it never counts as the stopping point.
        stopped_at = next(
            (sid for sid in reversed(STEP_IDS[:-1]) if sid in self.steps), STEP_IDS[0]
        )
        for step_id in STEP_IDS:
            if step_id not in self.steps:
                self.steps[step_id] = Step(
                    step_id, "skipped", f"not attempted: the wizard stopped at step '{stopped_at}'"
                )
        unmeasured = [
            name for name in ("reasoning", "resend_reasoning", "vision") if name in self.unmeasured
        ]
        logger.info(
            "wizard endpoint=%s model=%s duration_ms=%d requests=%d proposed=%s %s",
            self.endpoint.get("id"),
            self.model,
            int((time.monotonic() - started) * 1000),
            self.requests,
            proposed is not None,
            " ".join(f"{step_id}={self.steps[step_id].status}" for step_id in STEP_IDS),
        )
        return {
            "ran_at": datetime.now(UTC).isoformat(),
            "report": {
                "steps": [self.steps[step_id].out() for step_id in STEP_IDS],
                "endpoint_flags": self.flags,
            },
            "proposed": proposed,
            "unmeasured": unmeasured,
        }


async def run_wizard(
    endpoint: Mapping[str, Any],
    model: str,
    existing: Mapping[str, Any] | None,
    *,
    client: httpx.AsyncClient,
    request_timeout_s: float = REQUEST_TIMEOUT_S,
    on_step: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Run the seven steps against ``model`` on ``endpoint`` (an endpoints
    row as a mapping); ``existing`` is its ``model_settings`` row or None
    for a row-less model. Never writes anything.

    1. reachability: ``/v1/models`` lists the model, else steps 2–7 are
       skipped and there is no proposal — ``fail`` on a definitive failure
       (unreachable, a 4xx or 503, an unlisted model), ``inconclusive``
       on a timed-out or 504/502 listing, which says nothing about the model;
    2. cap: the counting prompt under a 10-token cap once per cap name,
       each alone — honoured means ``finish_reason: length``, corroborated
       by ``usage.completion_tokens`` when the endpoint volunteers it; no
       name honoured stops the run (report only); the endpoint's configured
       name is flagged when it is not the honoured one (including when it
       is neither of the two probed);
    3. usage: a streamed request with ``stream_options.include_usage`` —
       whether usage arrives, flagged against ``send_include_usage``;
    4. shape: the six-form matrix, twice each, classified by
       ``classify_matrix`` (with the double-cap retry when an ordering
       pair saturates);
    5. vision: a red and a blue 256×256 image under the fragment step 4
       PROPOSED (plain without one) — ``vision`` iff both colours are named;
    6. replay: only under a measured shape that reasons — series C and R,
       twice each, decided by ``replay_verdict``;
    7. context_length: asserted, not tested.

    Steps 3–6 build every request from step 2's honoured name and step 4's
    proposal, never from an existing row; ``request_timeout_s`` bounds each
    request. ``on_step`` (optional) is handed the steps finished so far as
    each one lands — the run takes minutes, so the caller can show progress
    without waiting for the whole result. Returns the result shape documented
    at the module top.
    """
    run = _Run(endpoint, model, existing, client, request_timeout_s, on_step)
    return await run.run()
