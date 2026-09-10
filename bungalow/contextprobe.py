"""The opt-in context-length probe: measures how large a prompt a model
accepts and PROPOSES ``context_length``.

Never part of a wizard run — it is the one measurement that puts a
full-window prompt through a shared GPU, so it runs on its own button. A
DESCENDING search: nominal sizes from ``PROBE_START_TOKENS`` halving down to
``PROBE_FLOOR_TOKENS`` until a request is accepted, then one bisection pass
between the last rejection and the first acceptance. Rejections are nearly
free (an engine counts tokens and refuses before any GPU work); the cost is
the single first accepted prefill.

Two rules from the wizard's "accepted is not honoured" idiom:

- every prompt opens with a NEEDLE the reply must echo (case-folded — a
  sentence-cased echo still honours the prompt) — an engine that silently
  drops the prompt's head answers 200 to the very first probe and would
  otherwise be measured at a million tokens; a reply that FINISHED without
  the needle is ``truncated``, counted as too large for the search and
  flagged, while one that ran out of the probe's own output cap
  (``finish_reason: length`` — a model still thinking) is evidence about
  nothing and stops the run instead;
- a timeout says nothing about size: the probe's own bound
  (``PROBE_REQUEST_TIMEOUT_S``), an httpx timeout or a router's 504 stops the
  run as ``inconclusive`` rather than reading as "too large".

Every probe goes out with reasoning OFF where the row has an off level and
plain otherwise: the window is a property of the engine, not of the level,
and a trace that eats the output cap would read as a dropped head.

The probe streams (an engine sends headers before the prefill, so the wait is
for the first chunk) and asks for usage: the proposal is the engine's own
``usage.prompt_tokens`` of the largest accepted probe, the nominal size only
when usage never arrived (``source`` says which). Nothing is written — the
route hands the result to the admin to confirm into the form.

Result shape::

    {"proposed_context_length": int | None,
     "source": "usage" | "estimate" | "engine" | None,
     "note": str | None,               # a caveat beside the proposal, when one applies
     "inconclusive": bool,
     "largest_accepted": int | None,     # nominal size of the largest accepted probe
     "engine_hint": int | None,          # a window an error body named, when one did
     "steps": [{"tokens": int, "outcome": Outcome, "detail": str,
                "seconds": float, "prompt_tokens": int | None}, ...]}

Steps carry counts, outcomes and scrubbed error lines; the prompt text (the
needle included) stays out of the result and out of the logs, which carry
the endpoint id, the model, durations and outcome counts.
"""

import asyncio
import re
import secrets
import string
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from bungalow import reasoning
from bungalow.log import logger
from bungalow.upstream import (
    UpstreamRejected,
    UpstreamTimeout,
    UpstreamUnreachable,
    probe_stream,
)
from bungalow.wizard import excerpt, usage_counts

Outcome = Literal["accepted", "rejected", "truncated", "timed out", "error"]

PROBE_START_TOKENS = 2**20
PROBE_FLOOR_TOKENS = 1024
# The reply only has to carry the needle back, but a model that thinks first
# spends the cap on its trace and answers without it; the wizard's order of
# magnitude leaves room for both and is still negligible beside the prefill.
PROBE_OUTPUT_CAP = 1024
# The level to probe at when the row has one (``reasoning.SWITCH_LEVELS``).
OFF_LEVEL = "off"
# Per probe: a full-window prefill on a slow local model runs minutes, so the
# wizard's 120 s would report a healthy engine as timed out.
PROBE_REQUEST_TIMEOUT_S = 600.0
PROBE_RUN_TIMEOUT_S = 1200.0
BISECTION_MAX_STEPS = 6
# Bisection stops once the bracket is this narrow (or 1/64 of the accepted
# size, whichever is larger): the proposal comes from usage, not the bracket.
BISECTION_MIN_RESOLUTION = 1024
BISECTION_RESOLUTION_DIVISOR = 64
# The prompt is sized in chars at this ratio; the engine's usage count is the
# proposal, so the ratio only has to land the search in the right region.
CHARS_PER_TOKEN = 4
NEEDLE_LETTERS = 8
NEEDLE_PREFIX = "The secret word is "
INSTRUCTION = "\n\nReply with only the secret word."
# Ordinary words, so a tokenizer sees roughly one token each and no engine
# treats the filler as a repeated pattern to compress.
FILLER_WORDS: tuple[str, ...] = (
    "the", "old", "road", "runs", "past", "quiet", "fields", "and", "low", "stone",
    "walls", "where", "tall", "grass", "bends", "under", "a", "wide", "grey", "sky",
    "while", "slow", "rivers", "carry", "leaves", "toward", "far", "hills", "in", "rain",
)  # fmt: skip
# The wizard's key is ``(endpoint_id, model)``; a probe in flight parks under
# ``(endpoint_id, model, PROGRESS_KEY_SUFFIX)`` in the same dict, so the two
# refuse each other without a second registry (both routes claim through
# ``routes.admin._claim_in_flight``, which checks both keys). The suffix keeps
# the wizard's progress GET, which reads the plain key, honest about there
# being no wizard run.
PROGRESS_KEY_SUFFIX = "measure-context"
# vLLM: "This model's maximum context length is N tokens"; llama.cpp names
# its "context size". Whatever the engine's wording, the number is a hint
# for the admin, never the proposal. The digit run is BOUNDED: the detail is
# an upstream's text, and an unbounded run would hit Python's 4300-digit
# int() limit (a ValueError inside the route that promises a 200) or reach
# the browser as a number JSON parses to Infinity.
ENGINE_HINT_MAX = 2**32
_ENGINE_HINT_RE = re.compile(
    r"(?:maximum context length|context size)\D{0,48}?(\d{1,15})", re.IGNORECASE
)


def make_needle() -> str:
    """Eight random lowercase letters, fresh per run — a fixed word could sit
    in a cache or a template."""
    return "".join(secrets.choice(string.ascii_lowercase) for _ in range(NEEDLE_LETTERS))


def _filler(chars: int) -> str:
    if chars <= 0:
        return ""
    unit = " ".join(FILLER_WORDS) + " "
    return (unit * (chars // len(unit) + 1))[:chars]


def build_prompt(tokens: int, needle: str) -> str:
    """The probe prompt for a nominal size: the needle sentence, filler to
    exactly ``tokens * CHARS_PER_TOKEN`` chars, then the instruction."""
    head = f"{NEEDLE_PREFIX}{needle}. "
    filler = _filler(tokens * CHARS_PER_TOKEN - len(head) - len(INSTRUCTION))
    return head + filler + INSTRUCTION


def engine_hint(detail: str) -> int | None:
    """The window an engine's rejection named, when its wording carries one
    and the number is a plausible window (1..``ENGINE_HINT_MAX``); None
    otherwise — the text is an upstream's, so nothing about it is trusted."""
    match = _ENGINE_HINT_RE.search(detail)
    if match is None:
        return None
    try:
        value = int(match.group(1))
    except ValueError:  # pragma: no cover — the pattern is bounded
        return None
    return value if 0 < value <= ENGINE_HINT_MAX else None


@dataclass
class Search:
    """The pure search over nominal sizes. ``accepted`` is the largest size
    that fit, ``rejected`` the smallest that did not (a truncation counts as
    not fitting). ``next_size()`` is None when the search is over: the floor
    was rejected, the start was accepted, or the bisection bracket is within
    resolution or out of steps."""

    start: int = PROBE_START_TOKENS
    floor: int = PROBE_FLOOR_TOKENS
    max_bisection_steps: int = BISECTION_MAX_STEPS
    accepted: int | None = None
    rejected: int | None = None
    bisection_steps: int = 0

    def next_size(self) -> int | None:
        if self.accepted is None:
            if self.rejected is None:
                return self.start
            half = self.rejected // 2
            return half if half >= self.floor else None
        if self.rejected is None or self.bisection_steps >= self.max_bisection_steps:
            return None
        resolution = max(BISECTION_MIN_RESOLUTION, self.accepted // BISECTION_RESOLUTION_DIVISOR)
        if self.rejected - self.accepted <= resolution:
            return None
        return (self.accepted + self.rejected) // 2

    def record(self, size: int, fits: bool) -> None:
        if self.accepted is not None:
            self.bisection_steps += 1
        if fits:
            self.accepted = size
        else:
            self.rejected = size


@dataclass(frozen=True, slots=True)
class Probe:
    """One probe's result. ``prompt_tokens`` is the engine's count when usage
    arrived with an accepted reply."""

    tokens: int
    outcome: Outcome
    detail: str
    seconds: float
    prompt_tokens: int | None = None

    def out(self) -> dict[str, Any]:
        return {
            "tokens": self.tokens,
            "outcome": self.outcome,
            "detail": self.detail,
            "seconds": round(self.seconds, 3),
            "prompt_tokens": self.prompt_tokens,
        }


class _Run:
    def __init__(
        self,
        endpoint: Mapping[str, Any],
        model: str,
        existing: Mapping[str, Any] | None,
        client: httpx.AsyncClient,
        request_timeout_s: float,
        run_timeout_s: float,
        clock: Callable[[], float],
    ) -> None:
        self.endpoint = dict(endpoint)
        self.model = model
        # Only ``model`` reaches the wire: the cap is explicit and the level's
        # fragment comes from the row. The rest keeps upstream.py's row
        # contract for a row-less model.
        self.model_settings: dict[str, Any] = (
            dict(existing)
            if existing is not None
            else {
                "model": model,
                "context_length": 8192,
                "max_output_tokens": 2048,
                **reasoning.ALWAYS_ON.columns(),
            }
        )
        # Reasoning OFF where the row has an off level, plain otherwise (a
        # dial has none, and a row-less model no fragments at all): the window
        # does not depend on the level, and a level that spends the output cap
        # thinking answers without the needle — a healthy engine read as one
        # that drops the prompt's head.
        levels = reasoning.config_from_row(existing).levels if existing is not None else ()
        self.level: str | None = OFF_LEVEL if OFF_LEVEL in levels else None
        self.client = client
        self.request_timeout_s = request_timeout_s
        self.run_timeout_s = run_timeout_s
        self.clock = clock
        self.needle = make_needle()
        self.steps: list[Probe] = []
        self.engine_hint: int | None = None

    async def _probe(self, size: int, timeout_s: float) -> Probe:
        messages = [{"role": "user", "content": build_prompt(size, self.needle)}]
        started = self.clock()

        def elapsed() -> float:
            return self.clock() - started

        try:
            result = await asyncio.wait_for(
                probe_stream(
                    self.endpoint,
                    self.model_settings,
                    messages,
                    client=self.client,
                    reasoning_level=self.level,
                    output_cap=PROBE_OUTPUT_CAP,
                    include_usage=True,
                ),
                timeout_s,
            )
        except TimeoutError:
            return Probe(
                size,
                "timed out",
                f"no reply within {timeout_s:g} s — a timeout says nothing about the size",
                elapsed(),
            )
        except UpstreamTimeout as exc:
            return Probe(size, "timed out", f"timed out: {excerpt(exc)}", elapsed())
        except UpstreamRejected as exc:
            line = f"HTTP {exc.status} — {excerpt(exc.detail)}"
            if exc.status == 504:
                # A router's upstream_timeout: it connected and the engine
                # went quiet — the same inconclusive answer as our own bound.
                return Probe(size, "timed out", line, elapsed())
            if 400 <= exc.status < 500:
                hint = engine_hint(exc.detail)
                if hint is not None:
                    self.engine_hint = hint
                return Probe(size, "rejected", line, elapsed())
            return Probe(size, "error", line, elapsed())
        except UpstreamUnreachable as exc:
            return Probe(size, "error", f"unreachable: {excerpt(exc)}", elapsed())
        except Exception as exc:  # noqa: BLE001 — a probe bug must not 500 the admin route
            logger.warning("context probe request raised %s", type(exc).__name__)
            return Probe(size, "error", f"unexpected error: {type(exc).__name__}", elapsed())
        prompt_tokens = (usage_counts(result["usage"]) or {}).get("prompt_tokens")
        # The needle in the reply — content, or a trace that quotes it —
        # proves the prompt's head reached the model. Case-folded: a model may
        # sentence-case its echo and still have honoured the prompt, while a
        # dropped head cannot produce those letters in any case.
        reply = f"{result['content']}\n{result['reasoning'] or ''}".casefold()
        if self.needle in reply:
            detail = (
                f"accepted; the engine counted {prompt_tokens} prompt tokens"
                if prompt_tokens is not None
                else "accepted; no usage arrived, so the size is the nominal estimate"
            )
            return Probe(size, "accepted", detail, elapsed(), prompt_tokens)
        if result["finish_reason"] == "length":
            # The reply ran out of OUR cap, not out of prompt: a model still
            # thinking says nothing about the size, so this is not evidence of
            # a dropped head and must not read as one. Inconclusive, and the
            # run stops rather than descending on a signal it cannot use.
            return Probe(
                size,
                "error",
                f"the reply hit the probe's {PROBE_OUTPUT_CAP}-token output cap before the "
                "secret word — inconclusive at this size, not evidence about the window",
                elapsed(),
                prompt_tokens,
            )
        return Probe(
            size,
            "truncated",
            "answered without the needle — either the engine dropped the prompt's head or the "
            "model could not recall it at this size; counted as too large unless the engine "
            "states its own limit",
            elapsed(),
            prompt_tokens,
        )

    async def run(self) -> dict[str, Any]:
        started = self.clock()
        deadline = started + self.run_timeout_s
        search = Search()
        stopped = False
        engine_backed: Probe | None = None
        while (size := search.next_size()) is not None:
            remaining = deadline - self.clock()
            if remaining <= 0:
                self.steps.append(
                    Probe(
                        size,
                        "timed out",
                        f"not sent: the run's {self.run_timeout_s:g} s bound was reached",
                        0.0,
                    )
                )
                stopped = True
                break
            probe = await self._probe(size, min(self.request_timeout_s, remaining))
            self.steps.append(probe)
            if probe.outcome == "accepted":
                search.record(size, True)
            elif probe.outcome in ("rejected", "truncated"):
                search.record(size, False)
            else:
                stopped = True
                break
            # The engine's own statement of its window (parsed from a
            # rejection) outranks the needle: on a long-context model, recall
            # of the secret word can fail well before the engine's real limit
            # (on one 262k-token model tested it faded from ~150k tokens while
            # 200k-token prompts were taken), so the needle alone would
            # propose a window far below the true one. One 200 — with
            # or without the needle — at half the stated limit or more proves
            # the statement is about THIS model, and the search can stop.
            if self.engine_hint is not None and probe.outcome in ("accepted", "truncated"):
                measured = probe.prompt_tokens if probe.prompt_tokens is not None else probe.tokens
                if measured >= self.engine_hint // 2:
                    engine_backed = probe
                    break
        accepted = [p for p in self.steps if p.outcome == "accepted"]
        largest = max(accepted, key=lambda p: p.tokens) if accepted else None
        proposed: int | None = None
        source: str | None = None
        note: str | None = None
        if engine_backed is not None:
            inconclusive = False
            proposed, source = self.engine_hint, "engine"
            if engine_backed.outcome == "truncated":
                measured = (
                    engine_backed.prompt_tokens
                    if engine_backed.prompt_tokens is not None
                    else engine_backed.tokens
                )
                note = (
                    f"the model answered a {measured}-token prompt without recalling the secret "
                    "word: long-context recall fades before the window ends, so the window is "
                    f"the engine's stated {self.engine_hint} — expect recall past roughly "
                    f"{measured} tokens to be unreliable"
                )
        else:
            inconclusive = stopped or largest is None
            if not inconclusive and largest is not None:
                if largest.prompt_tokens is not None:
                    proposed, source = largest.prompt_tokens, "usage"
                else:
                    proposed, source = largest.tokens, "estimate"
                if any(p.outcome == "truncated" for p in self.steps):
                    note = (
                        "some sizes answered without the secret word — either the engine drops "
                        "the prompt's head or the model cannot recall at that length; without a "
                        "stated limit the proposal is the largest size where it did"
                    )
        outcomes = " ".join(
            f"{name.replace(' ', '_')}={sum(1 for p in self.steps if p.outcome == name)}"
            for name in ("accepted", "rejected", "truncated", "timed out", "error")
        )
        logger.info(
            "context_probe endpoint=%s model=%s duration_ms=%d steps=%d proposed=%s source=%s "
            "inconclusive=%s %s",
            self.endpoint.get("id"),
            self.model,
            int((self.clock() - started) * 1000),
            len(self.steps),
            proposed,
            source,
            inconclusive,
            outcomes,
        )
        return {
            "proposed_context_length": proposed,
            "source": source,
            "inconclusive": inconclusive,
            "largest_accepted": largest.tokens if largest is not None else None,
            "engine_hint": self.engine_hint,
            "note": note,
            "steps": [p.out() for p in self.steps],
        }


async def measure_context(
    endpoint: Mapping[str, Any],
    model: str,
    existing: Mapping[str, Any] | None,
    *,
    client: httpx.AsyncClient,
    request_timeout_s: float = PROBE_REQUEST_TIMEOUT_S,
    run_timeout_s: float = PROBE_RUN_TIMEOUT_S,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Run the descending probe against ``model`` on ``endpoint`` (an
    endpoints row as a mapping); ``existing`` is its ``model_settings`` row
    or None for a row-less model. Writes nothing.

    Each probe streams a prompt of the nominal size (needle first, filler at
    ``CHARS_PER_TOKEN``, the echo instruction last) under
    ``PROBE_OUTPUT_CAP`` with usage requested and reasoning off (the row's
    ``off`` level when it has one, else plain), bounded by
    ``request_timeout_s`` and by what is left of ``run_timeout_s``. A 4xx is
    ``rejected`` (a window named in the body lands in ``engine_hint``); a
    reply carrying the needle, in either channel and in any case, is
    ``accepted``; one that finished without it is ``truncated`` and counts as
    too large; one that hit the output cap without it is an ``error`` (the
    cap, not the window); a timeout of any kind (the bound, httpx, a router's
    504) or any other failure stops the run, inconclusive. The run is also inconclusive when
    the floor is rejected or no probe was accepted at all. When a rejection
    named the engine's window and a later probe reached at least half of
    it, the proposal is that stated window (``source`` ``engine``);
    otherwise it is the largest accepted probe's usage count (``source``
    ``usage``), or its nominal size when usage never arrived
    (``estimate``). ``clock`` is injected for the run-bound test.
    """
    run = _Run(endpoint, model, existing, client, request_timeout_s, run_timeout_s, clock)
    return await run.run()
