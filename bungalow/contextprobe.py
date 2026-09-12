"""The opt-in context-length probe: measures how large a prompt a model
accepts AND recalls, and PROPOSES ``context_length``.

Never part of a wizard run — it is the one measurement that puts a
full-window prompt through a shared GPU, so it runs on its own button. Two
phases. A DESCENT: nominal sizes from ``PROBE_START_TOKENS`` halving down to
``PROBE_FLOOR_TOKENS`` until one is accepted. Then a CLIMB back toward the
last size known too large: bisection, where every rejection (free — an
engine counts tokens and refuses before any GPU work) narrows the bracket
from above, and the next reply the engine actually PROCESSED ends the run —
accepted, it is the proposal; without the needle, recall ends between the
two sizes and the earlier acceptance stands. So a run costs the first
accepted prefill plus at most one more in the climb — a reply without the
needle during the descent is a prefill too (an engine that drops the
prompt's head, a recall that ends before the window) — and lands within
about a sixty-fourth of the smaller of the engine's limit and the model's
recall.

Only a v1 endpoint is assumed: ``/v1/chat/completions`` streams, a 4xx is a
refusal, and ``usage.prompt_tokens`` is the engine's count when it arrives.
Nothing is read from an error's wording — an engine that names its window
in a rejection is not relied on (it once was; the number it names is the
engine's limit, which a model can stop recalling well before, and the
recall-safe size is what ``context_length`` should hold).

Rules from the wizard's "accepted is not honoured" idiom:

- every prompt opens with a NEEDLE the reply must echo (case-folded — a
  sentence-cased echo still honours the prompt) — an engine that silently
  drops the prompt's head answers 200 to the very first probe and would
  otherwise be measured at a million tokens; a reply that FINISHED without
  the needle is ``truncated``, counted as too large, while one that ran out
  of the probe's own output cap (``finish_reason: length`` — a model still
  thinking) is evidence about nothing and stops the run instead;
- a timeout says nothing about size: an httpx timeout or a router's 504
  stops the run — but the largest size accepted so far is still proposed,
  marked stopped early.

There is NO time bound of the probe's own after the response headers: like
a generation, the elapsed clock and Cancel are the timeout (a full-window
prefill on a slow dense model is minutes, and a bound that fires at 90 %
of one — measured — throws that prefill away). The shared client's connect
timeout still applies, so a dead host fails fast. ``cancel`` (an
``asyncio.Event``) closes the in-flight request — the engine releases its
slot on the disconnect — records a ``cancelled`` step and ends the run
with what was measured so far. ``on_step`` publishes the steps as they
land and the size in flight, so a page can list them live.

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
     "source": "usage" | "estimate" | None,
     "inconclusive": bool,             # nothing was accepted
     "stopped_early": bool,            # cancelled / timed out / errored before the search ended
     "largest_accepted": int | None,   # nominal size of the largest accepted probe
     "note": str | None,               # a caveat beside the proposal, when one applies
     "steps": [{"tokens": int, "outcome": Outcome, "detail": str,
                "seconds": float, "prompt_tokens": int | None}, ...]}

Steps carry counts, outcomes and scrubbed error lines; the prompt text (the
needle included) stays out of the result and out of the logs, which carry
the endpoint id, the model, durations and outcome counts.
"""

import asyncio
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

Outcome = Literal["accepted", "rejected", "truncated", "timed out", "error", "cancelled"]
# The three outcomes the search learns from; the rest stop it.
Verdict = Literal["accepted", "rejected", "truncated"]

PROBE_START_TOKENS = 2**20
PROBE_FLOOR_TOKENS = 1024
# The reply only has to carry the needle back, but a model that thinks first
# spends the cap on its trace and answers without it; the wizard's order of
# magnitude leaves room for both and is still negligible beside the prefill.
PROBE_OUTPUT_CAP = 1024
# The level to probe at when the row has one (``reasoning.SWITCH_LEVELS``).
OFF_LEVEL = "off"
# The climb's safety net: rejections are near-free, so the bracket normally
# closes on resolution (below) long before this.
CLIMB_MAX_STEPS = 8
# The climb stops once the bracket is this narrow (or 1/64 of the accepted
# size, whichever is larger): the proposal comes from usage, not the bracket.
CLIMB_MIN_RESOLUTION = 1024
CLIMB_RESOLUTION_DIVISOR = 64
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

# ``on_step(steps, current)``: the steps so far (``Probe.out()`` dicts) and
# the nominal size in flight, None between probes and at the end.
ProgressCallback = Callable[[list[dict[str, Any]], int | None], None]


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


@dataclass
class Search:
    """The pure search over nominal sizes. ``accepted`` is the largest size
    that fit (needle echoed), ``too_large`` the smallest that did not (a
    rejection or a truncation). ``next_size()`` is None when the search is
    over: the floor was rejected, the start was accepted, the climb reached a
    processed reply, or its bracket is within resolution or out of steps.

    Descent: halve from ``start`` until accepted. Climb: bisect between
    ``accepted`` and ``too_large``; a rejection narrows from above and the
    climb goes on (it cost nothing), while the next PROCESSED reply ends it —
    accepted (the new proposal) or truncated (recall ends between the two).
    """

    start: int = PROBE_START_TOKENS
    floor: int = PROBE_FLOOR_TOKENS
    max_climb_steps: int = CLIMB_MAX_STEPS
    accepted: int | None = None
    too_large: int | None = None
    climb_steps: int = 0
    done: bool = False

    def next_size(self) -> int | None:
        if self.done:
            return None
        if self.accepted is None:
            if self.too_large is None:
                return self.start
            half = self.too_large // 2
            return half if half >= self.floor else None
        if self.too_large is None or self.climb_steps >= self.max_climb_steps:
            return None
        resolution = max(CLIMB_MIN_RESOLUTION, self.accepted // CLIMB_RESOLUTION_DIVISOR)
        if self.too_large - self.accepted <= resolution:
            return None
        return (self.accepted + self.too_large) // 2

    def record(self, size: int, verdict: Verdict) -> None:
        climbing = self.accepted is not None
        if climbing:
            self.climb_steps += 1
        if verdict == "accepted":
            self.accepted = size
            if climbing:
                self.done = True
        else:
            self.too_large = size
            if climbing and verdict == "truncated":
                self.done = True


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
        clock: Callable[[], float],
        cancel: asyncio.Event | None,
        on_step: ProgressCallback | None,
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
        self.clock = clock
        self.cancel = cancel
        self.on_step = on_step
        self.needle = make_needle()
        self.steps: list[Probe] = []

    def _publish(self, current: int | None) -> None:
        if self.on_step is not None:
            self.on_step([p.out() for p in self.steps], current)

    async def _probe(self, size: int) -> Probe:
        messages = [{"role": "user", "content": build_prompt(size, self.needle)}]
        started = self.clock()

        def elapsed() -> float:
            return self.clock() - started

        # The request is its own task so a cancel can close it mid-prefill
        # (the engine releases the slot on the disconnect) while this run
        # goes on to record the step and finish with what it has. No bound of
        # the probe's own: after headers the wait is the prefill.
        request = asyncio.ensure_future(
            probe_stream(
                self.endpoint,
                self.model_settings,
                messages,
                client=self.client,
                reasoning_level=self.level,
                output_cap=PROBE_OUTPUT_CAP,
                include_usage=True,
            )
        )
        try:
            if self.cancel is None:
                result = await request
            else:
                waiter = asyncio.ensure_future(self.cancel.wait())
                try:
                    done, _ = await asyncio.wait(
                        {request, waiter}, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    waiter.cancel()
                if request not in done:
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)
                    return Probe(
                        size, "cancelled", "stopped by the admin; the request was closed", elapsed()
                    )
                result = request.result()
        except UpstreamTimeout as exc:
            return Probe(size, "timed out", f"timed out: {excerpt(exc)}", elapsed())
        except UpstreamRejected as exc:
            line = f"HTTP {exc.status} — {excerpt(exc.detail)}"
            if exc.status == 504:
                # A router's upstream_timeout: it connected and the engine
                # went quiet — a timeout, evidence about nothing.
                return Probe(size, "timed out", line, elapsed())
            if 400 <= exc.status < 500:
                return Probe(size, "rejected", line, elapsed())
            return Probe(size, "error", line, elapsed())
        except UpstreamUnreachable as exc:
            return Probe(size, "error", f"unreachable: {excerpt(exc)}", elapsed())
        except asyncio.CancelledError:
            # The RUN was cancelled (loop teardown, a caller's wait_for):
            # asyncio.wait never cancels its members, so close the request
            # ourselves rather than leave the prefill streaming.
            request.cancel()
            raise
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
            "answered without the secret word — either the engine dropped the prompt's head "
            "or the model cannot recall across this size; counted as too large",
            elapsed(),
            prompt_tokens,
        )

    async def run(self) -> dict[str, Any]:
        started = self.clock()
        search = Search()
        # Why the search did not run to its end, when it did not.
        stopped: str | None = None
        while (size := search.next_size()) is not None:
            if self.cancel is not None and self.cancel.is_set():
                self.steps.append(Probe(size, "cancelled", "not sent: stopped by the admin", 0.0))
                stopped = "cancelled"
                break
            self._publish(size)
            probe = await self._probe(size)
            self.steps.append(probe)
            self._publish(None)
            if probe.outcome in ("accepted", "rejected", "truncated"):
                search.record(size, probe.outcome)  # type: ignore[arg-type]
            else:
                stopped = probe.outcome
                break
        self._publish(None)
        accepted = [p for p in self.steps if p.outcome == "accepted"]
        largest = max(accepted, key=lambda p: p.tokens) if accepted else None
        proposed: int | None = None
        source: str | None = None
        note: str | None = None
        if largest is not None:
            if largest.prompt_tokens is not None:
                proposed, source = largest.prompt_tokens, "usage"
            else:
                proposed, source = largest.tokens, "estimate"
        inconclusive = largest is None
        stopped_early = stopped is not None
        truncated = [p for p in self.steps if p.outcome == "truncated"]
        if largest is not None and stopped_early:
            note = (
                f"{stopped} after {len(self.steps)} probes: the proposal is the largest size "
                "accepted so far"
            )
        elif largest is not None and truncated:
            above = min(truncated, key=lambda p: p.tokens)
            note = (
                f"the model answered a {above.tokens}-token prompt without the secret word: "
                "either the engine drops the prompt's head or its recall ends between "
                f"{largest.tokens} and {above.tokens} tokens — the proposal is the largest size "
                "it recalled at"
            )
        outcomes = " ".join(
            f"{name.replace(' ', '_')}={sum(1 for p in self.steps if p.outcome == name)}"
            for name in ("accepted", "rejected", "truncated", "timed out", "error", "cancelled")
        )
        logger.info(
            "context_probe endpoint=%s model=%s duration_ms=%d steps=%d proposed=%s source=%s "
            "inconclusive=%s stopped_early=%s %s",
            self.endpoint.get("id"),
            self.model,
            int((self.clock() - started) * 1000),
            len(self.steps),
            proposed,
            source,
            inconclusive,
            stopped_early,
            outcomes,
        )
        return {
            "proposed_context_length": proposed,
            "source": source,
            "inconclusive": inconclusive,
            "stopped_early": stopped_early,
            "largest_accepted": largest.tokens if largest is not None else None,
            "note": note,
            "steps": [p.out() for p in self.steps],
        }


async def measure_context(
    endpoint: Mapping[str, Any],
    model: str,
    existing: Mapping[str, Any] | None,
    *,
    client: httpx.AsyncClient,
    cancel: asyncio.Event | None = None,
    on_step: ProgressCallback | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Run the probe against ``model`` on ``endpoint`` (an endpoints row as a
    mapping); ``existing`` is its ``model_settings`` row or None for a
    row-less model. Writes nothing.

    Each probe streams a prompt of the nominal size (needle first, filler at
    ``CHARS_PER_TOKEN``, the echo instruction last) under ``PROBE_OUTPUT_CAP``
    with usage requested and reasoning off (the row's ``off`` level when it
    has one, else plain), with no time bound of its own. A 4xx is
    ``rejected``; a reply carrying the needle, in either channel and in any
    case, is ``accepted``; one that finished without it is ``truncated`` and
    counts as too large; one that hit the output cap without it is an
    ``error`` (the cap, not the window); a timeout (httpx, a router's 504),
    any other failure, or ``cancel`` being set stops the run. Whatever ended
    it, the proposal is the largest accepted probe's usage count (``source``
    ``usage``), or its nominal size when usage never arrived (``estimate``);
    ``inconclusive`` when nothing was accepted, ``stopped_early`` when the
    search did not run to its end. ``on_step`` is called with the steps so
    far and the size in flight (None between probes). ``clock`` is injected
    for the tests.
    """
    run = _Run(endpoint, model, existing, client, clock, cancel, on_step)
    return await run.run()
