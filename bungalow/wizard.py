"""The admin configuration wizard: measures a model and PROPOSES its
settings row.

Nine steps, on an admin's click and scheduled by nothing else. Every request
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
                  "reasoning_fragments", "resend_reasoning", "vision", "tools",
                  "tool_pictures", "picture_tokens"} | None,
     "unmeasured": ["reasoning" | "resend_reasoning" | "vision" | "tools"
                    | "tool_pictures", ...]}

``picture_tokens`` is the measured cost of one picture at the copy size
(the larger of a portrait page and a square), never below
``attachments.IMAGE_TOKEN_ESTIMATE`` — or the row's value (None without
one) when this run measured none.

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
import math
import re
import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from PIL import Image

from bungalow import reasoning, toolloop, tools, upstream
from bungalow.attachments import IMAGE_TOKEN_ESTIMATE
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
    "tools",
    "tool_pictures",
    "context_length",
)
# Steps 3–8 send this cap under the honoured name (their controls send
# TOOLS_BASELINE_CAP; retries twice this) — enough for a full trace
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
# Step 7: a dummy tool in the file tools' own conventions (sorted keys, no
# extra properties, one required string), the prompt that asks for it, and
# the control — the same request without tools, capped short, sent before
# each level's first call so a busy or restarting model is never recorded
# as one that refuses tools.
TOOLS_PROMPT = (
    "Use the get_code_word tool to find today's code word, then reply with only the code word."
)
CODE_WORD_TOOL: dict[str, Any] = {
    "function": {
        "description": "Returns today's code word.",
        "name": "get_code_word",
        "parameters": {
            "additionalProperties": False,
            "properties": {"reason": {"description": "Why you need it.", "type": "string"}},
            "required": ["reason"],
            "type": "object",
        },
    },
    "type": "function",
}
TOOLS_BASELINE_CAP = 16
# A refusal from the router or a gateway says the model wasn't reached in a
# state to judge, whatever else it says; so does a 429, load shed or a rate
# limit (the router's ``router_busy``) — try again shortly, not "never".
GATEWAY_STATUSES = frozenset({429, 502, 503, 504})
GATEWAY_CODES = frozenset(
    {"model_not_running", "upstream_timeout", "upstream_error", "router_busy"}
)
# Step 8: a ready-made conversation in which get_pictures was called and its
# result carries the pictures — after a control whose result says, as
# view_file would, that no picture could be loaded (a model that still names
# a colour is guessing), and an unjudged baseline whose result is the
# pictures' own text alone, so the prompt_tokens difference is exactly what
# the pictures cost. The call id is nine alphanumerics, the strictest
# template's rule.
PICTURES_PROMPT = (
    "Use the get_pictures tool to see today's pictures, then reply with only the colours you"
    " see, in order: left before right, the first picture before the second."
)
PICTURES_TOOL: dict[str, Any] = {
    "function": {
        "description": "Returns today's pictures.",
        "name": "get_pictures",
        "parameters": {
            "additionalProperties": False,
            "properties": {"reason": {"description": "Why you need them.", "type": "string"}},
            "required": ["reason"],
            "type": "object",
        },
    },
    "type": "function",
}
PICTURES_CALL: dict[str, Any] = {
    "id": "pictures1",
    "name": "get_pictures",
    "arguments": '{"reason": "to see the pictures"}',
}
PICTURES_RESULT_TEXT = "Today's pictures follow, in order."
PICTURES_CONTROL_TEXT = "Today's pictures couldn't be loaded; none follow."
# Two colours in one picture (left, right), then two one-colour pictures in
# order — never one colour alone: a model once guessed "red" with no picture.
PICTURE_SPLIT: tuple[tuple[str, tuple[int, int, int]], ...] = (
    ("yellow", (235, 200, 20)),
    ("purple", (120, 40, 160)),
)
PICTURE_PAIR: tuple[tuple[str, tuple[int, int, int]], ...] = (
    ("green", (20, 160, 40)),
    ("blue", (20, 40, 220)),
)
COLOUR_WORDS: dict[str, tuple[str, ...]] = {"purple": ("purple", "violet")}
# Every colour the step shows: an answer naming one its pictures lack (or
# the control, which has none) is guessing.
PICTURE_COLOURS: tuple[str, ...] = tuple(name for name, _ in (*PICTURE_SPLIT, *PICTURE_PAIR))
# Each level runs the two-colour picture and the pair this many times; every
# one must be named in order. The first round is the cold one; in the last
# the two-colour picture is a square, the largest copy at the size.
PICTURE_ROUNDS = 3
# The attachment copy size's default; the route passes the one in force.
PAGE_DIM = 2048
_SYLLABLES = ("ba", "de", "fi", "go", "ku", "la", "me", "no", "pi", "ro", "su", "ta", "vo", "ze")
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
    code: str | None = None
    # What ``upstream.step_calls`` reads of the response; never reported.
    step: Mapping[str, Any] | None = None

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


def code_word() -> str:
    """A fresh pseudo-word for one trial: seen only through the tool result,
    never stored, reported or logged."""
    return "".join(secrets.choice(_SYLLABLES) for _ in range(4))


@dataclass(slots=True)
class Trial:
    """One call-then-answer trial of the tools step. ``failed`` is the
    request that was refused or failed, for the classification."""

    outcome: str = "error"
    detail: str = ""
    call: Sample | None = None
    answer: Sample | None = None
    calls: int = 0
    id_present: bool = False
    name_ok: bool = False
    arguments_parsed: bool = False
    finish_reason: str | None = None
    cut_by_usage: bool = False
    said_code_word: bool = False
    failed: Sample | None = None

    def report(self) -> dict[str, Any]:
        # Never the arguments, the content, the code word or the name returned.
        return {
            "outcome": self.outcome,
            "detail": self.detail,
            "call": self.call.report() if self.call is not None else None,
            "answer": self.answer.report() if self.answer is not None else None,
            "calls": self.calls,
            "id_present": self.id_present,
            "name_ok": self.name_ok,
            "arguments_parsed": self.arguments_parsed,
            "finish_reason": self.finish_reason,
            "cut_by_usage": self.cut_by_usage,
            "said_code_word": self.said_code_word,
        }


def _cut_by_usage(sample: Sample) -> bool:
    step = sample.step or {}
    completion, cap = step.get("completion_tokens"), step.get("output_cap")
    return isinstance(completion, int) and isinstance(cap, int) and completion >= cap


def classify_tools(trial: Trial, baseline: Sample) -> str:
    """One level's verdict from its last trial and the control before it:
    ``pass``; ``refused`` — a 4xx other than 429, or a 500, on a request
    with tools after the control was accepted, and no gateway's say
    (definitive); ``info`` — a
    request accepted and not honoured (no call, bad arguments, no code
    word); ``inconclusive`` — a call cut or an answer saturated even at the
    retry's cap; else ``unmeasured`` (timed out, a transport error, a
    gateway, or a control that failed as well)."""
    if trial.outcome == "answered":
        return "pass"
    if trial.outcome in ("no call", "bad arguments", "no code word"):
        return "info"
    if trial.outcome in ("cut", "saturated"):
        return "inconclusive"
    failed = trial.failed
    if trial.outcome == "rejected" and _definitive(failed) and baseline.accepted:
        return "refused"
    return "unmeasured"


def _definitive(failed: Sample | None) -> bool:
    """A refusal that is the engine's answer: a 4xx other than 429, or a
    500, with no gateway's say."""
    return (
        failed is not None
        and failed.status is not None
        and 400 <= failed.status <= 500
        and failed.status not in GATEWAY_STATUSES
        and failed.code not in GATEWAY_CODES
    )


@dataclass(slots=True)
class PictureTrial:
    """One request of the picture step (its retry at twice the cap when the
    answer was cut): ``seen`` — every colour named, in order, and no other
    (``stray``); ``not seen`` — answered without them, out of order or with
    a colour the pictures lack; ``saturated`` — cut at twice the cap; else
    the failed request's outcome."""

    kind: str
    pictures: int
    outcome: str = "error"
    request: Sample | None = None
    retry: Sample | None = None
    named: bool = False
    in_order: bool = False
    stray: bool = False
    per_picture: int | None = None

    @property
    def last(self) -> Sample | None:
        return self.retry if self.retry is not None else self.request

    def report(self) -> dict[str, Any]:
        # Booleans only: never the answer or the colours it named.
        return {
            "kind": self.kind,
            "pictures": self.pictures,
            "outcome": self.outcome,
            "named": self.named,
            "in_order": self.in_order,
            "stray": self.stray,
            "per_picture": self.per_picture,
            "request": self.request.report() if self.request is not None else None,
            "retry": self.retry.report() if self.retry is not None else None,
        }


def classify_pictures(trials: Sequence[PictureTrial], control: Sample) -> str:
    """One level's verdict from its trials (they stop at the first that
    wasn't seen) and the control before them: ``guessed`` — the control,
    with no picture, answered in colours (``guesses``); ``pass`` — every picture
    named in order; ``info`` — a picture accepted and not seen (a miss in
    any round is a model that doesn't see them reliably); ``refused`` — a
    definitive refusal after an accepted control; ``flaky`` — that refusal
    after an earlier trial of the same kind (the same request) saw;
    ``inconclusive`` — an answer cut even at twice the cap; else
    ``unmeasured`` (a timeout, a transport error, a gateway, or a control
    that failed as well)."""
    if control.accepted and guesses(control.content):
        return "guessed"
    if not trials:
        return "unmeasured"
    last = trials[-1]
    if last.outcome == "seen":
        return "pass"
    if last.outcome == "not seen":
        return "info"
    if last.outcome == "saturated":
        return "inconclusive"
    if last.outcome == "rejected" and _definitive(last.last) and control.accepted:
        again = any(t.outcome == "seen" and t.kind == last.kind for t in trials[:-1])
        return "flaky" if again else "refused"
    return "unmeasured"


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


# Any colour name, for judging the control's answer by how much of it is
# colours; with any word ending "n't", the words that make it a refusal.
ANY_COLOURS = frozenset({
    "red", "orange", "yellow", "green", "blue", "purple", "violet", "pink",
    "brown", "black", "white", "grey", "gray", "teal", "cyan", "magenta", "indigo",
})
HEDGE_WORDS = frozenset({
    "no", "not", "none", "nothing", "cannot", "unable", "missing", "unavailable", "failed",
})


def control_answer(text: str) -> dict[str, Any]:
    """How the control's answer reads, as counts — never its words: how many
    words, how many name a colour, how many of the step's colours it names,
    and whether it refuses."""
    words = re.findall(r"[a-z']+", text.lower().replace("\u2019", "'"))
    step = {c for c in PICTURE_COLOURS if set(words) & set(COLOUR_WORDS.get(c, (c,)))}
    return {
        "words": len(words),
        "colour_words": sum(1 for word in words if word in ANY_COLOURS),
        "step_colours": len(step),
        "hedged": any(word in HEDGE_WORDS or word.endswith("n't") for word in words),
    }


def guesses(text: str) -> bool:
    """A control answer is a guess when it is mostly colour names, or names
    two of the step's colours without refusing — one colour inside a
    sentence that says no picture came is not. Density ignores refusal
    words on purpose: "Not sure: yellow, purple." guesses, so "Not red, not
    blue." counts as one too."""
    counts = control_answer(text)
    dense = counts["colour_words"] >= 1 and 2 * counts["colour_words"] >= counts["words"]
    return dense or (counts["step_colours"] >= 2 and not counts["hedged"])


def names_any(text: str, colours: Sequence[str]) -> bool:
    """Whether any of ``colours`` (or a ``COLOUR_WORDS`` synonym) is a whole
    word of ``text``."""
    words = set(re.findall(r"[a-z]+", text.lower()))
    return any(words & set(COLOUR_WORDS.get(colour, (colour,))) for colour in colours)


def names_in_order(text: str, colours: Sequence[str]) -> tuple[bool, bool]:
    """The picture predicate → ``(named, in_order)``: every colour appears as
    a whole word of ``text`` (``COLOUR_WORDS`` lists accepted synonyms), and
    their first appearances come in the order given."""
    words = re.findall(r"[a-z]+", text.lower())
    firsts: list[int] = []
    for colour in colours:
        accepted = COLOUR_WORDS.get(colour, (colour,))
        at = next((i for i, word in enumerate(words) if word in accepted), None)
        if at is None:
            return False, False
        firsts.append(at)
    return True, firsts == sorted(firsts)


def page_size(dim: int) -> tuple[int, int]:
    """A portrait page copy's size at ``dim`` on the long side (A-series
    proportions: 1448×2048 at the default)."""
    return max(1, round(dim / math.sqrt(2))), dim


@functools.cache
def picture_data_url(
    colours: tuple[tuple[int, int, int], ...], dim: int = PAGE_DIM, *, square: bool = False
) -> str:
    """A page-sized PNG as a data URL — a portrait page, or ``square`` at
    ``dim`` a side: one colour, or two halves (left, right)."""
    width, height = (dim, dim) if square else page_size(dim)
    image = Image.new("RGB", (width, height), colours[0])
    if len(colours) > 1:
        image.paste(colours[1], (width // 2, 0, width, height))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


def picture_messages(
    pictures: Sequence[str] | None, *, baseline: bool = False
) -> list[dict[str, Any]]:
    """The picture step's conversation: the prompt, the step that called
    get_pictures, and its result — saying no picture could be loaded (the
    control), the pictures' text alone (the cost baseline), or that text
    then the pictures in order, as content parts."""
    text = PICTURES_RESULT_TEXT if baseline else PICTURES_CONTROL_TEXT
    result = toolloop.tool_message(PICTURES_CALL["id"], PICTURES_CALL["name"], text)
    if pictures is not None:
        result["content"] = [
            {"type": "text", "text": PICTURES_RESULT_TEXT},
            *({"type": "image_url", "image_url": {"url": url}} for url in pictures),
        ]
    return [_user(PICTURES_PROMPT), toolloop.step_message("", None, [PICTURES_CALL]), result]


def _prompt_tokens(sample: Sample) -> int | None:
    return (usage_counts(sample.usage) or {}).get("prompt_tokens") if sample.accepted else None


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
        max_image_dim: int = PAGE_DIM,
    ) -> None:
        self.endpoint = dict(endpoint)
        self.max_image_dim = max_image_dim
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
        tools: Sequence[Mapping[str, Any]] | None = None,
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
                    tools=tools,
                ),
                self.timeout_s,
            )
        except TimeoutError:
            return Sample("timed out", detail=f"timed out after {self.timeout_s:g} s")
        except UpstreamTimeout as exc:
            return Sample("timed out", detail=f"timed out: {excerpt(exc)}")
        except UpstreamRejected as exc:
            return Sample(
                "rejected",
                status=exc.status,
                detail=f"HTTP {exc.status} — {excerpt(exc.detail)}",
                code=exc.code,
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
            step={
                key: result.get(key)
                for key in ("tool_calls", "finish_raw", "completion_tokens", "output_cap")
            },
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
            # A gateway's refusal says nothing of the model: unmeasured.
            if sample.outcome == "rejected" and _definitive(sample):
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

    def _tool_levels(self, struct: Mapping[str, Any] | None) -> list[tuple[str, dict[str, Any]]]:
        """The levels the tools step measures: the proposal's lowest and its
        default (once when they are the same), each with its fragment; a
        plain request without a measured shape."""
        if struct is None:
            return [("plain", {})]
        config = reasoning.validate_struct(struct)
        levels = dict.fromkeys((reasoning.lowest_level(config), config.default))
        return [(level, dict(config.fragments[level])) for level in levels]

    async def _tool_trial(
        self, fragment: Mapping[str, Any], include_usage: bool, cap: int
    ) -> Trial:
        """Leg A asks for the tool; ``upstream.step_calls`` judges it as the
        loop would. Leg B replays the call and its result as the loop builds
        them (``toolloop.step_message``/``tool_message``, the trace replayed)
        and looks for the code word, as a whole word, in the answer."""
        word = code_word()
        prompt = [_user(TOOLS_PROMPT)]
        common: dict[str, Any] = {
            "extra_body": fragment,
            "output_cap": cap,
            "include_usage": include_usage,
            "tools": [CODE_WORD_TOOL],
        }
        first = await self._call(prompt, **common)
        trial = Trial(call=first, finish_reason=first.finish_reason)
        if not first.accepted:
            trial.outcome, trial.detail, trial.failed = first.outcome, first.detail, first
            return trial
        raw = [c for c in (first.step or {}).get("tool_calls") or () if isinstance(c, Mapping)]
        trial.calls = len(raw)
        trial.id_present = bool(raw) and all(c.get("id") for c in raw)
        trial.finish_reason = excerpt((first.step or {}).get("finish_raw") or "none")
        trial.cut_by_usage = _cut_by_usage(first)
        step = upstream.step_calls(first.step or {})
        if step.final:
            trial.outcome, trial.detail = "no call", "answered without calling the tool"
            return trial
        trial.name_ok = all(c.name == CODE_WORD_TOOL["function"]["name"] for c in step.calls)
        trial.arguments_parsed = all(
            c.parsed is not None and isinstance(c.parsed.get("reason"), str) for c in step.calls
        )
        if step.cut:
            trial.outcome, trial.detail = "cut", "the call was cut off at the cap"
            return trial
        if not (trial.name_ok and trial.arguments_parsed):
            trial.outcome, trial.detail = "bad arguments", "the call's name or arguments were wrong"
            return trial
        history = [
            *prompt,
            toolloop.step_message(
                first.content, first.reasoning or None, [c.stored() for c in step.calls]
            ),
            *(toolloop.tool_message(c.id, c.name, word) for c in step.calls),
        ]
        second = await self._call(history, **common)
        trial.answer = second
        if not second.accepted:
            trial.outcome, trial.detail, trial.failed = second.outcome, second.detail, second
            return trial
        trial.said_code_word = names_colour(second.content, word)
        if trial.said_code_word:
            trial.outcome, trial.detail = "answered", "called the tool and answered with its result"
        elif second.finish_reason == "length" or _cut_by_usage(second):
            trial.outcome, trial.detail = "saturated", "the answer was cut off at the cap"
        else:
            trial.outcome, trial.detail = "no code word", "the answer didn't use the tool's result"
        return trial

    async def _tools(self, struct: Mapping[str, Any] | None) -> bool:
        """Step 7: whether the model calls a tool and answers from its result,
        at the proposal's lowest and default levels, cold then warm — each
        level's first call right after the control (the same request without
        tools). A call cut or an answer saturated is retried once at twice
        the cap. Only a refusal after an accepted control proposes False as
        measured, and not one after the level's cold trial answered (flaky);
        a timeout, a transport error or a gateway leaves ``tools`` unmeasured
        and carries the row's value."""
        include_usage = bool(self.endpoint.get("send_include_usage", True))
        matrix: dict[str, dict[str, Any]] = {}
        verdicts: dict[str, str] = {}
        measured_overhead: int | None = None
        usage_seen = False
        for label, fragment in self._tool_levels(struct):
            baseline = await self._call(
                [_user(TOOLS_PROMPT)],
                extra_body=fragment,
                output_cap=TOOLS_BASELINE_CAP,
                include_usage=include_usage,
            )
            cold = await self._tool_trial(fragment, include_usage, WIZARD_OUTPUT_CAP)
            warm = (
                cold
                if cold.outcome in ("rejected", "timed out", "error")
                else await self._tool_trial(fragment, include_usage, WIZARD_OUTPUT_CAP)
            )
            entry: dict[str, Any] = {
                "fragment": fragment,
                "baseline": baseline.report(),
                "cold": cold.report(),
                "warm": warm.report(),
            }
            last = warm
            if warm.outcome in ("cut", "saturated"):
                last = await self._tool_trial(fragment, include_usage, 2 * WIZARD_OUTPUT_CAP)
                entry["retry"] = {"cap": 2 * WIZARD_OUTPUT_CAP, **last.report()}
            entry["outcome"] = last.outcome
            matrix[label] = entry
            verdict = classify_tools(last, baseline)
            if verdict == "refused" and cold.outcome == "answered":
                # The cold trial just showed tools work; a refusal after it is
                # a one-off, not the engine's answer.
                verdict = "flaky"
            verdicts[label] = verdict
            usage_seen = (
                usage_seen
                or baseline.usage is not None
                or any(
                    trial.call is not None and trial.call.usage is not None
                    for trial in (cold, warm, last)
                )
            )
            if measured_overhead is None and cold.call is not None:
                with_tools = (usage_counts(cold.call.usage) or {}).get("prompt_tokens")
                without = (usage_counts(baseline.usage) or {}).get("prompt_tokens")
                if with_tools is not None and without is not None:
                    measured_overhead = with_tools - without
        data: dict[str, Any] = {
            "tool": CODE_WORD_TOOL["function"]["name"],
            "matrix": matrix,
            # Stored for revisiting the estimate's allowance, not shown.
            "overhead": {
                "measured": measured_overhead,
                "reckoned": tools.reckoned_tokens([CODE_WORD_TOOL]),
            },
            "usage_seen": usage_seen,
        }
        levels = ", ".join(f"{label} {entry['outcome']}" for label, entry in matrix.items())
        carried = bool((self.existing or {}).get("tools") or False)
        for verdict in ("refused", "info", "flaky", "unmeasured", "inconclusive"):
            label = next((name for name, v in verdicts.items() if v == verdict), None)
            if label is None:
                continue
            failed = matrix[label]
            if verdict == "refused":
                self.steps["tools"] = Step(
                    "tools",
                    "fail",
                    f"the engine refused a request with tools ({levels}) while the same request"
                    " without them was accepted",
                    data,
                )
                return False
            if verdict == "info":
                self.steps["tools"] = Step(
                    "tools",
                    "info",
                    f"requests with tools were accepted but not honoured ({levels}) — tools"
                    " proposed off",
                    data,
                )
                return False
            self.unmeasured.add("tools")
            status: Status = "inconclusive" if verdict == "inconclusive" else "fail"
            why = {
                "flaky": "flaky: the model answered with tools cold, then was refused warm",
                "unmeasured": (
                    "the model couldn't be measured (a timeout, an error or a gateway's refusal)"
                ),
                "inconclusive": "the call or the answer was cut off even at double the cap",
            }[verdict]
            self.steps["tools"] = Step(
                "tools",
                status,
                f"{why} ({levels}; {failed['outcome']} at {label}) — the current setting is"
                " carried, unmeasured",
                data,
            )
            return carried
        self.steps["tools"] = Step(
            "tools",
            "pass",
            f"called the tool and answered from its result at every level ({levels})",
            data,
        )
        return True

    async def _picture_trial(
        self,
        kind: str,
        pictures: Sequence[str],
        colours: Sequence[str],
        fragment: Mapping[str, Any],
        include_usage: bool,
        control_tokens: int | None,
    ) -> PictureTrial:
        """One request with the pictures in the tool result, retried once at
        twice the cap when the answer was cut before naming them."""
        trial = PictureTrial(kind, len(pictures))
        messages = picture_messages(pictures)
        for cap in (WIZARD_OUTPUT_CAP, 2 * WIZARD_OUTPUT_CAP):
            sample = await self._call(
                messages,
                extra_body=fragment,
                output_cap=cap,
                include_usage=include_usage,
                tools=[PICTURES_TOOL],
            )
            if trial.request is None:
                trial.request = sample
            else:
                trial.retry = sample
            if not sample.accepted:
                trial.outcome = sample.outcome
                return trial
            prompt = _prompt_tokens(sample)
            if prompt is not None and control_tokens is not None:
                trial.per_picture = -(-(prompt - control_tokens) // len(pictures))
            trial.named, trial.in_order = names_in_order(sample.content, colours)
            others = [colour for colour in PICTURE_COLOURS if colour not in colours]
            trial.stray = names_any(sample.content, others)
            if trial.named and trial.in_order and not trial.stray:
                trial.outcome = "seen"
                return trial
            if not (sample.finish_reason == "length" or _cut_by_usage(sample)):
                trial.outcome = "not seen"
                return trial
        trial.outcome = "saturated"
        return trial

    async def _picture_level(
        self, fragment: Mapping[str, Any], include_usage: bool
    ) -> tuple[Sample, Sample | None, list[PictureTrial]]:
        """The control, the cost baseline, then ``PICTURE_ROUNDS`` rounds of
        the two-colour picture and the pair, stopping at the first trial not
        seen — none (and no baseline) after a control that guessed."""
        control = await self._call(
            picture_messages(None),
            extra_body=fragment,
            output_cap=TOOLS_BASELINE_CAP,
            include_usage=include_usage,
            tools=[PICTURES_TOOL],
        )
        if classify_pictures([], control) == "guessed":
            return control, None, []
        baseline = await self._call(
            picture_messages(None, baseline=True),
            extra_body=fragment,
            output_cap=TOOLS_BASELINE_CAP,
            include_usage=include_usage,
            tools=[PICTURES_TOOL],
        )
        control_tokens = _prompt_tokens(baseline)
        dim = self.max_image_dim
        split = tuple(rgb for _, rgb in PICTURE_SPLIT)
        split_names = [name for name, _ in PICTURE_SPLIT]
        pair = (
            "pair",
            [picture_data_url((rgb,), dim) for _, rgb in PICTURE_PAIR],
            [name for name, _ in PICTURE_PAIR],
        )
        trials: list[PictureTrial] = []
        for number in range(PICTURE_ROUNDS):
            first = (
                ("square", [picture_data_url(split, dim, square=True)], split_names)
                if number == PICTURE_ROUNDS - 1
                else ("split", [picture_data_url(split, dim)], split_names)
            )
            for kind, pictures, colours in (first, pair):
                trial = await self._picture_trial(
                    kind, pictures, colours, fragment, include_usage, control_tokens
                )
                trials.append(trial)
                if trial.outcome != "seen":
                    return control, baseline, trials
        return control, baseline, trials

    async def _tool_pictures(self, struct: Mapping[str, Any] | None) -> tuple[bool, int | None]:
        """Step 8 → ``(tool_pictures, picture_tokens)``: whether the model
        names what a picture in a tool result shows, at the tools step's
        levels, and what one costs it. Runs only when the vision and tools
        steps passed (a prerequisite measured as a miss proposes off even
        when the other couldn't be measured). Passes only when every trial
        at every level named its colours in order, and no other, AND a cost
        was measured (without usage an undercount could overflow a reply).
        Only a refusal after an accepted control, a picture not seen, or a
        control that answered in colours (a guess) proposes False as measured —
        not a refusal after the same request saw (flaky); a timeout, a
        transport error or a gateway leaves ``tool_pictures`` unmeasured and
        carries the row's value. The cost is recorded whenever measured, as
        ``max(IMAGE_TOKEN_ESTIMATE, measured)`` — the largest per-picture
        ``prompt_tokens`` difference against the control, portrait pages
        and the square alike — else carried."""
        existing = self.existing or {}
        carried = bool(existing.get("tool_pictures") or False)
        carried_cost = existing.get("picture_tokens")
        ready = all(
            sid in self.steps and self.steps[sid].status == "pass" for sid in ("vision", "tools")
        )
        if not ready:
            # A prerequisite measured as a miss decides, whatever the other.
            missed = any(
                sid in self.steps
                and sid not in self.unmeasured
                and self.steps[sid].status != "pass"
                for sid in ("vision", "tools")
            )
            if not missed and {"vision", "tools"} & self.unmeasured:
                self.unmeasured.add("tool_pictures")
                self.steps["tool_pictures"] = Step(
                    "tool_pictures",
                    "skipped",
                    "not run: the vision or tools check couldn't be measured this run — the"
                    " current setting is carried, unmeasured",
                )
                return carried, carried_cost
            self.steps["tool_pictures"] = Step(
                "tool_pictures",
                "skipped",
                "not run: it needs the vision and tools checks to pass — tool pictures"
                " proposed off",
            )
            return False, carried_cost
        include_usage = bool(self.endpoint.get("send_include_usage", True))
        matrix: dict[str, dict[str, Any]] = {}
        verdicts: dict[str, str] = {}
        costs: list[int] = []
        controls_failed = False
        for label, fragment in self._tool_levels(struct):
            control, baseline, trials = await self._picture_level(fragment, include_usage)
            controls_failed = controls_failed or not control.accepted
            verdicts[label] = classify_pictures(trials, control)
            matrix[label] = {
                "fragment": fragment,
                "control": {
                    **control.report(),
                    **(control_answer(control.content) if control.accepted else {}),
                },
                "baseline": baseline.report() if baseline is not None else None,
                "trials": [trial.report() for trial in trials],
                "seen": sum(1 for trial in trials if trial.outcome == "seen"),
                "outcome": trials[-1].outcome if trials else verdicts[label],
            }
            costs.extend(trial.per_picture for trial in trials if trial.per_picture is not None)
        measured = max(costs) if costs else None
        cost = max(IMAGE_TOKEN_ESTIMATE, measured) if measured is not None else carried_cost
        dim = self.max_image_dim
        width, height = page_size(dim)
        data: dict[str, Any] = {
            "tool": PICTURES_TOOL["function"]["name"],
            "size": [[width, height], [dim, dim]],
            "rounds": PICTURE_ROUNDS,
            "matrix": matrix,
            "cost": {"measured": measured, "picture_tokens": cost},
        }
        total = 2 * PICTURE_ROUNDS
        levels = ", ".join(
            f"{label} {entry['seen']}/{total} seen"
            if verdicts[label] == "pass"
            else f"{label} {entry['outcome']}"
            for label, entry in matrix.items()
        )
        for verdict in ("refused", "guessed", "info", "flaky", "unmeasured", "inconclusive"):
            label = next((name for name, v in verdicts.items() if v == verdict), None)
            if label is None:
                continue
            if verdict == "guessed":
                self.steps["tool_pictures"] = Step(
                    "tool_pictures",
                    "info",
                    "the model answered in colours with no picture in the tool result (the"
                    f" control) at {label} ({levels}): it guesses — tool pictures proposed off",
                    data,
                )
                return False, cost
            if verdict == "refused":
                self.steps["tool_pictures"] = Step(
                    "tool_pictures",
                    "fail",
                    f"the engine refused pictures in a tool result ({levels}) while the same"
                    " result as text alone was accepted — tool pictures proposed off",
                    data,
                )
                return False, cost
            if verdict == "info":
                missed = matrix[label]["trials"][-1]
                which = (
                    "the two pictures" if missed["kind"] == "pair" else "the two-colour picture"
                )
                if missed["stray"]:
                    how = "named colours it wasn't shown"
                elif missed["named"]:
                    how = "named out of order"
                else:
                    how = "not both named"
                self.steps["tool_pictures"] = Step(
                    "tool_pictures",
                    "info",
                    f"pictures in a tool result were accepted but not seen: {which} {how} at"
                    f" {label} ({levels}) — tool pictures proposed off",
                    data,
                )
                return False, cost
            self.unmeasured.add("tool_pictures")
            status: Status = "inconclusive" if verdict == "inconclusive" else "fail"
            why = {
                "flaky": "flaky: the model saw the pictures, then a request was refused",
                "unmeasured": (
                    "the model couldn't be measured (a timeout, an error or a gateway's refusal)"
                ),
                "inconclusive": "an answer was cut off even at double the cap",
            }[verdict]
            self.steps["tool_pictures"] = Step(
                "tool_pictures",
                status,
                f"{why} ({levels}) — the current setting is carried, unmeasured",
                data,
            )
            return carried, cost
        if measured is None:
            # Why usage is missing is the report's to say (no usage arrived).
            why = (
                "the control request failed, so what a picture costs couldn't be measured"
                if controls_failed
                else "what a picture costs couldn't be measured"
            )
            self.unmeasured.add("tool_pictures")
            self.steps["tool_pictures"] = Step(
                "tool_pictures",
                "inconclusive",
                f"named every picture's colours in order ({levels}), but {why} — the current"
                " setting is carried, unmeasured",
                data,
            )
            return carried, cost
        self.steps["tool_pictures"] = Step(
            "tool_pictures",
            "pass",
            f"named every picture's colours in order at every level ({levels}); a"
            f" {width}×{height} or {dim}×{dim} picture costs at most about {measured} prompt"
            f" tokens, counted as {cost}",
            data,
        )
        return True, cost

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
                tools_ok = await self._tools(struct if measured else None)
                self._progress()
                pictures_ok, picture_tokens = await self._tool_pictures(
                    struct if measured else None
                )
                self._progress()
                proposed = {
                    **struct,
                    "resend_reasoning": resend,
                    "vision": vision,
                    "tools": tools_ok,
                    "tool_pictures": pictures_ok,
                    "picture_tokens": picture_tokens,
                }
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
            name
            for name in ("reasoning", "resend_reasoning", "vision", "tools", "tool_pictures")
            if name in self.unmeasured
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
    max_image_dim: int = PAGE_DIM,
) -> dict[str, Any]:
    """Run the nine steps against ``model`` on ``endpoint`` (an endpoints
    row as a mapping); ``existing`` is its ``model_settings`` row or None
    for a row-less model. Never writes anything.

    1. reachability: ``/v1/models`` lists the model, else steps 2–9 are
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
    7. tools: a dummy tool called and answered from, at the proposal's
       lowest and default levels (plain without a shape), after a control
       without tools (``_tools``, ``classify_tools``);
    8. tool_pictures: only when vision and tools passed — pictures at the
       copy size for ``max_image_dim`` (portrait pages, and a square) in a
       tool result, named in order at the same levels after a text-only
       control, and their cost (``_tool_pictures``, ``classify_pictures``);
    9. context_length: asserted, not tested.

    Steps 3–8 build every request from step 2's honoured name and step 4's
    proposal, never from an existing row; ``request_timeout_s`` bounds each
    request. ``on_step`` (optional) is handed the steps finished so far as
    each one lands — the run takes minutes, so the caller can show progress
    without waiting for the whole result. Returns the result shape documented
    at the module top.
    """
    run = _Run(endpoint, model, existing, client, request_timeout_s, on_step, max_image_dim)
    return await run.run()
