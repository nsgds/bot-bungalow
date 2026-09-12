"""The context-length probe: the pure search (descend, climb, stop rules), the
prompt (needle first, sized by the ratio), the runner against the fake's
window/truncation/delay knobs — every outcome and what it does to the search
— no time bound of its own, cancel mid-prefill keeping what was measured,
the live step callback, reasoning off and the endpoint's cap name riding each
probe, no prompt text in the result or the logs; and the routes — the POST
answering 202 for a run the server owns, the GET's live progress, the cancel
route that stops a run, 409 in BOTH directions against the wizard and another probe
sharing ``app.state.wizard_progress``, never writing ``model_settings`` or
``wizard_runs``, 404/422/403, a landed result on upstream misbehaviour.

Unit tests call ``measure_context`` directly with a MockTransport-backed
client; route tests go through the app.
"""

import asyncio
import itertools
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import as_admin, as_user, make_settings, seed_model
from fake_openai import FakeOpenAI, ReasoningPolicy
from fastapi import FastAPI

from bungalow import contextprobe, reasoning
from bungalow import wizard as wizard_module
from bungalow.contextprobe import (
    CHARS_PER_TOKEN,
    CLIMB_MAX_STEPS,
    CLIMB_MIN_RESOLUTION,
    CLIMB_RESOLUTION_DIVISOR,
    INSTRUCTION,
    NEEDLE_PREFIX,
    PROBE_FLOOR_TOKENS,
    PROBE_OUTPUT_CAP,
    PROBE_START_TOKENS,
    PROGRESS_KEY_SUFFIX,
    Search,
    build_prompt,
    make_needle,
    measure_context,
)
from bungalow.db import connect, db_path
from bungalow.upstream import UpstreamRejected, est_prompt_tokens, make_client

JSON = {"Content-Type": "application/json"}
# Sizes the descent visits, 2**20 down to the floor.
DESCENT = [PROBE_START_TOKENS >> i for i in range(11)]
# What a 40 000-token window yields: five rejections, 32768 accepted, then
# the climb — free rejections narrowing from above until the next processed
# reply, 36864 accepted, ends the run. Two prefills in all.
WINDOW_40K_STEPS: list[tuple[int, str]] = [
    (1048576, "rejected"),
    (524288, "rejected"),
    (262144, "rejected"),
    (131072, "rejected"),
    (65536, "rejected"),
    (32768, "accepted"),
    (49152, "rejected"),
    (40960, "rejected"),
    (36864, "accepted"),
]


def endpoint_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "ep1",
        "name": "test",
        "base_url": "http://llm.internal",
        "api_key": None,
        "output_cap_param": "max_tokens",
        "send_include_usage": 1,
    }
    row.update(overrides)
    return row


def model_row(preset: str = "always_on", **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "ms1",
        "endpoint_id": "ep1",
        "model": "test-model",
        "enabled": 1,
        "context_length": 8192,
        "vision": 0,
        "max_output_tokens": 4096,
        "display_name": None,
        **reasoning.validate_struct(reasoning.preset_values(preset)).columns(),
    }
    row.update(overrides)
    return row


@pytest.fixture
def fake() -> FakeOpenAI:
    return FakeOpenAI(models=["test-model"])


@pytest.fixture
async def upstream_client(fake: FakeOpenAI) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client(make_settings(Path("/tmp/unused")), transport=fake.transport) as c:
        yield c


async def measure(client: httpx.AsyncClient, **kwargs: Any) -> dict[str, Any]:
    result = await measure_context(
        kwargs.pop("endpoint", endpoint_row()),
        kwargs.pop("model", "test-model"),
        kwargs.pop("existing", None),
        client=client,
        **kwargs,
    )
    assert set(result) == {
        "proposed_context_length",
        "source",
        "inconclusive",
        "stopped_early",
        "largest_accepted",
        "note",
        "steps",
    }
    for step in result["steps"]:
        assert set(step) == {"tokens", "outcome", "detail", "seconds", "prompt_tokens"}
        assert isinstance(step["seconds"], float) and step["seconds"] >= 0
    return result


def outcomes(result: dict[str, Any]) -> list[tuple[int, str]]:
    return [(s["tokens"], s["outcome"]) for s in result["steps"]]


def probe_bodies(fake: FakeOpenAI) -> list[dict[str, Any]]:
    return [b for b in fake.completion_bodies() if NEEDLE_PREFIX in b["messages"][0]["content"]]


# --- the pure parts --------------------------------------------------------------


def test_contract_constants() -> None:
    assert PROBE_START_TOKENS == 2**20
    assert PROBE_FLOOR_TOKENS == 1024
    # Room for a thinking model to reach the word, still nothing beside a
    # full-window prefill.
    assert PROBE_OUTPUT_CAP == 1024
    assert CLIMB_MAX_STEPS == 8
    assert CLIMB_MIN_RESOLUTION == 1024
    assert CLIMB_RESOLUTION_DIVISOR == 64
    assert CHARS_PER_TOKEN == 4
    assert PROGRESS_KEY_SUFFIX == "measure-context"
    # No time bound of the probe's own: the clock and Cancel are the timeout.
    assert not any(name.endswith("TIMEOUT_S") for name in dir(contextprobe))


def test_needle_is_eight_fresh_lowercase_letters() -> None:
    needle = make_needle()
    assert len(needle) == 8 and needle.isalpha() and needle.islower()
    assert make_needle() != needle


def test_prompt_is_sized_by_the_ratio_with_the_needle_first() -> None:
    needle = "abcdefgh"
    for tokens in (PROBE_FLOOR_TOKENS, 40960, PROBE_START_TOKENS):
        prompt = build_prompt(tokens, needle)
        assert len(prompt) == tokens * CHARS_PER_TOKEN
        assert est_prompt_tokens([{"role": "user", "content": prompt}]) == tokens
        assert prompt.startswith(f"{NEEDLE_PREFIX}{needle}. ")
        assert prompt.endswith(INSTRUCTION)
        assert prompt.count(needle) == 1  # the filler never contains it


def test_search_descends_halving_then_climbs_to_the_next_processed_reply() -> None:
    """The 40k oracle, step by step: halve until accepted, then bisect where
    a rejection (free) narrows from above and an acceptance ends the run."""
    search = Search()
    visited: list[int] = []
    while (size := search.next_size()) is not None:
        visited.append(size)
        search.record(size, "accepted" if size <= 40000 else "rejected")
    assert visited == [tokens for tokens, _ in WINDOW_40K_STEPS]
    assert (search.accepted, search.too_large, search.done) == (36864, 40960, True)


def test_search_stop_rules() -> None:
    # The start accepted: nothing above it to climb toward.
    search = Search()
    search.record(search.next_size() or 0, "accepted")
    assert search.accepted == PROBE_START_TOKENS and search.next_size() is None
    # Every size down to the floor rejected: the descent ends, nothing accepted.
    search = Search()
    sizes: list[int] = []
    while (size := search.next_size()) is not None:
        sizes.append(size)
        search.record(size, "rejected")
    assert sizes == DESCENT and search.accepted is None
    # A truncation in the descent is "too large" like a rejection.
    search = Search()
    search.record(2**20, "truncated")
    assert search.next_size() == 2**19
    # The climb: a truncation ENDS it (recall ends between the two) with the
    # earlier acceptance standing.
    search.record(2**19, "accepted")
    assert search.next_size() == 3 * 2**18
    search.record(3 * 2**18, "truncated")
    assert search.next_size() is None and search.accepted == 2**19
    # A wide bracket climbs at most CLIMB_MAX_STEPS times (a safety net: with a
    # power-of-two start the 1/64 resolution lands at the same step).
    search = Search(max_climb_steps=2)
    search.record(2**20, "rejected")
    search.record(2**19, "accepted")
    assert search.next_size() == 3 * 2**18
    search.record(3 * 2**18, "rejected")
    assert search.next_size() == 5 * 2**17
    search.record(5 * 2**17, "rejected")
    assert search.climb_steps == 2 and search.next_size() is None
    # The lo // 64 resolution: at 2**19 accepted the bracket needs six halvings
    # when every climb probe is rejected.
    search = Search()
    search.record(2**20, "rejected")
    search.record(2**19, "accepted")
    steps = 0
    while (size := search.next_size()) is not None:
        search.record(size, "rejected")
        steps += 1
    assert steps == 6
    assert search.too_large is not None and search.too_large - (search.accepted or 0) <= 2**19 // 64




# --- the runner -------------------------------------------------------------------


async def test_search_against_a_40k_window(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Rejections down to the first acceptance, then the climb: two free
    rejections and the next processed reply, accepted, ends the run. The
    rejection's wording names the window; nothing reads it."""
    fake.max_context_tokens = 40000
    result = await measure(upstream_client)
    assert outcomes(result) == WINDOW_40K_STEPS
    assert result["proposed_context_length"] == 36864
    assert result["source"] == "usage"
    assert result["largest_accepted"] == 36864
    assert result["inconclusive"] is False
    assert result["stopped_early"] is False
    assert result["note"] is None
    for step in result["steps"]:
        if step["outcome"] == "rejected":
            assert step["prompt_tokens"] is None
            assert step["detail"].startswith("HTTP 400 — ")
        else:
            assert step["prompt_tokens"] == step["tokens"]  # the fake counts chars // 4
            assert "accepted" in step["detail"]
    bodies = probe_bodies(fake)
    assert [b["max_tokens"] for b in bodies] == [PROBE_OUTPUT_CAP] * len(WINDOW_40K_STEPS)
    needles = set()
    for body, (tokens, _) in zip(bodies, WINDOW_40K_STEPS, strict=True):
        assert body["stream"] is True
        assert body["stream_options"] == {"include_usage": True}
        assert body["model"] == "test-model"
        assert "reasoning_effort" not in body and "chat_template_kwargs" not in body
        [message] = body["messages"]
        assert message["role"] == "user"
        assert len(message["content"]) == tokens * CHARS_PER_TOKEN
        assert message["content"].startswith(NEEDLE_PREFIX)
        assert message["content"].endswith(INSTRUCTION)
        needles.add(message["content"][len(NEEDLE_PREFIX) :].split(".", 1)[0])
    assert len(needles) == 1  # one needle per run


async def test_without_usage_the_proposal_is_the_nominal_estimate(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.max_context_tokens = 40000
    fake.stream_usage = False
    result = await measure(upstream_client)
    assert outcomes(result) == WINDOW_40K_STEPS
    assert result["proposed_context_length"] == 36864
    assert result["source"] == "estimate"
    assert all(s["prompt_tokens"] is None for s in result["steps"])
    assert "nominal estimate" in result["steps"][-1]["detail"]


async def test_the_proposal_is_the_engines_count_not_the_nominal_size(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """The fake's usage normally equals the nominal size (it counts chars //
    4), so proposing the wrong one would pass the window test; an engine
    whose tokenizer counts differently tells the two apart."""
    fake.max_context_tokens = 40000
    fake.usage_extra = {"prompt_tokens": 37001}
    result = await measure(upstream_client)
    assert outcomes(result) == WINDOW_40K_STEPS
    assert result["largest_accepted"] == 36864  # the nominal size, kept apart
    assert result["proposed_context_length"] == 37001
    assert result["source"] == "usage"
    accepted = [s for s in result["steps"] if s["outcome"] == "accepted"]
    assert accepted and all(s["prompt_tokens"] == 37001 for s in accepted)


async def test_start_size_accepted_ends_the_search(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    result = await measure(upstream_client)
    assert outcomes(result) == [(PROBE_START_TOKENS, "accepted")]
    assert result["proposed_context_length"] == PROBE_START_TOKENS
    assert result["source"] == "usage"
    assert result["inconclusive"] is False
    assert result["stopped_early"] is False


async def test_truncating_engine_is_inconclusive_with_every_step_truncated(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """An engine that drops the prompt's head answers 200 to everything; the
    missing needle counts each size as too large, down to the floor."""
    fake.truncate_head = True
    result = await measure(upstream_client)
    assert outcomes(result) == [(size, "truncated") for size in DESCENT]
    assert result["proposed_context_length"] is None
    assert result["source"] is None
    assert result["inconclusive"] is True
    assert result["stopped_early"] is False  # the search ran to its end
    assert result["largest_accepted"] is None
    assert result["note"] is None
    assert all("without the secret word" in s["detail"] for s in result["steps"])
    assert all(s["prompt_tokens"] == s["tokens"] for s in result["steps"])  # usage still shown


async def test_floor_rejected_is_inconclusive(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.max_context_tokens = 500
    result = await measure(upstream_client)
    assert outcomes(result) == [(size, "rejected") for size in DESCENT]
    assert result["proposed_context_length"] is None
    assert result["inconclusive"] is True
    assert result["largest_accepted"] is None
    assert result["stopped_early"] is False


async def test_truncation_above_the_window_brackets_it_like_a_rejection() -> None:
    """A context-shifting engine: over the window it answers without the
    needle, under it the echo — the descent treats the former as too large,
    and in the climb the first truncation ends the run with the acceptance
    below it standing (each truncation was a prefill, so the climb does not
    go on spending them)."""

    class Shifting(FakeOpenAI):
        window = 40000

        def _handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/v1/chat/completions"):
                body = json.loads(request.content.decode())
                self.truncate_head = est_prompt_tokens(body["messages"]) > self.window
            return super()._handle(request)

    fake = Shifting(models=["test-model"])
    async with make_client(make_settings(Path("/tmp/unused")), transport=fake.transport) as c:
        result = await measure(c)
    assert outcomes(result) == [(tokens, "truncated") for tokens, _ in WINDOW_40K_STEPS[:5]] + [
        (32768, "accepted"),
        (49152, "truncated"),
    ]
    assert result["proposed_context_length"] == 32768
    assert result["source"] == "usage"
    assert result["inconclusive"] is False
    assert result["stopped_early"] is False
    assert "recall ends between 32768 and 49152" in result["note"]  # the ambiguity is stated


async def test_a_fading_recall_ends_the_climb_below_the_engines_window(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Measured on a 262k model: the engine took 200k-token prompts but the
    needle stopped coming back from ~150k. The recall-safe size is what
    context_length should hold, so the proposal is the largest size the model
    recalled at — the engine's stated window in the rejection is not read."""
    fake.max_context_tokens = 40000
    fake.recall_limit_tokens = 20000
    result = await measure(upstream_client)
    assert outcomes(result) == WINDOW_40K_STEPS[:5] + [
        (32768, "truncated"),
        (16384, "accepted"),
        (24576, "truncated"),
    ]
    assert result["proposed_context_length"] == 16384
    assert result["source"] == "usage"
    assert result["inconclusive"] is False
    assert result["stopped_early"] is False
    assert result["largest_accepted"] == 16384
    assert "24576-token prompt without the secret word" in result["note"]
    assert "recall ends between 16384 and 24576" in result["note"]


async def test_needle_quoted_in_a_trace_counts_as_accepted() -> None:
    """A reasoning model may answer inside its trace; a trace that quotes the
    needle proves the head arrived just as content would."""

    class Thinks(FakeOpenAI):
        def _handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/v1/chat/completions"):
                body = json.loads(request.content.decode())
                needle = body["messages"][0]["content"][len(NEEDLE_PREFIX) :].split(".", 1)[0]
                self.script_stream([{"reasoning_content": f"the word was {needle}, so"}])
            return super()._handle(request)

    fake = Thinks(models=["test-model"])
    async with make_client(make_settings(Path("/tmp/unused")), transport=fake.transport) as c:
        result = await measure(c)
    assert outcomes(result) == [(PROBE_START_TOKENS, "accepted")]
    assert result["inconclusive"] is False


async def test_a_sentence_cased_echo_counts_as_accepted() -> None:
    """A model that capitalises the word has still honoured the prompt; a
    dropped head cannot produce those letters in any case."""

    class Capitalises(FakeOpenAI):
        def _handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/v1/chat/completions"):
                body = json.loads(request.content.decode())
                needle = body["messages"][0]["content"][len(NEEDLE_PREFIX) :].split(".", 1)[0]
                self.script_stream([f"{needle.capitalize()}."])
            return super()._handle(request)

    fake = Capitalises(models=["test-model"])
    async with make_client(make_settings(Path("/tmp/unused")), transport=fake.transport) as c:
        result = await measure(c)
    assert outcomes(result) == [(PROBE_START_TOKENS, "accepted")]
    assert result["inconclusive"] is False
    assert result["proposed_context_length"] == PROBE_START_TOKENS


async def test_a_reply_that_burns_the_output_cap_stops_the_run_without_a_verdict(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """A model with no off level that thinks past the cap answers without the
    needle for a reason that says nothing about the size: one step, inconclusive
    — not a descent that reads a healthy engine as one dropping the head."""
    fake.reasoning_policy = ReasoningPolicy(
        forms={"plain": 4 * PROBE_OUTPUT_CAP + 400}, channel="reasoning_content"
    )
    result = await measure(upstream_client, existing=model_row("always_on"))
    assert outcomes(result) == [(PROBE_START_TOKENS, "error")]
    assert "output cap" in result["steps"][0]["detail"]
    assert result["inconclusive"] is True
    assert result["proposed_context_length"] is None
    assert len(probe_bodies(fake)) == 1


async def test_a_thinking_row_is_measured_with_its_off_level(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """The window is the engine's, not the level's: a switch row defaulted to
    on — whose on form would spend the whole cap thinking — is probed off, so
    one prefill reaches a proposal."""
    fake.reasoning_policy = ReasoningPolicy(
        forms={"on": 4 * PROBE_OUTPUT_CAP + 400, "off": 0}, channel="reasoning_content"
    )
    result = await measure(
        upstream_client, existing=model_row("switch_enable_thinking", reasoning_default="on")
    )
    assert outcomes(result) == [(PROBE_START_TOKENS, "accepted")]
    assert result["proposed_context_length"] == PROBE_START_TOKENS
    assert result["inconclusive"] is False
    assert len(probe_bodies(fake)) == 1


async def test_cancel_mid_prefill_closes_the_request_and_ends_the_run(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Headers arrive, the first chunk does not (a prefill in progress):
    setting ``cancel`` closes the request at once — no waiting out the
    prefill — records a cancelled step, and the run lands with nothing
    accepted: inconclusive and stopped early."""
    fake.first_chunk_delay_s = 5.0
    cancel = asyncio.Event()
    asyncio.get_running_loop().call_later(0.05, cancel.set)
    started = asyncio.get_running_loop().time()
    result = await measure(upstream_client, cancel=cancel)
    elapsed = asyncio.get_running_loop().time() - started
    assert outcomes(result) == [(PROBE_START_TOKENS, "cancelled")]
    assert "stopped by the admin" in result["steps"][0]["detail"]
    assert result["inconclusive"] is True
    assert result["stopped_early"] is True
    assert result["proposed_context_length"] is None
    assert result["source"] is None
    assert len(probe_bodies(fake)) == 1
    assert elapsed < 2.0


async def test_cancel_after_an_acceptance_keeps_it_as_the_proposal(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The climb's first probe is parked (a long prefill); cancel lands the run
    with the descent's acceptance proposed, marked stopped early, and the
    parked request closed rather than awaited."""
    fake.max_context_tokens = 40000
    cancel = asyncio.Event()
    reached = asyncio.Event()
    real_stream = contextprobe.probe_stream

    async def parking_stream(*args: Any, **kwargs: Any) -> dict[str, Any]:
        size = est_prompt_tokens(args[2])
        if size == 49152:  # the climb's first probe
            reached.set()
            await asyncio.sleep(60)
        return await real_stream(*args, **kwargs)

    monkeypatch.setattr(contextprobe, "probe_stream", parking_stream)
    run = asyncio.create_task(measure(upstream_client, cancel=cancel))
    await asyncio.wait_for(reached.wait(), 5)
    cancel.set()
    result = await asyncio.wait_for(run, 5)
    assert outcomes(result) == WINDOW_40K_STEPS[:6] + [(49152, "cancelled")]
    assert result["proposed_context_length"] == 32768
    assert result["source"] == "usage"
    assert result["largest_accepted"] == 32768
    assert result["inconclusive"] is False
    assert result["stopped_early"] is True
    assert result["note"] == (
        "cancelled after 7 probes: the proposal is the largest size accepted so far"
    )
    # A cancel set BEFORE the next send is recorded without sending.
    cancel = asyncio.Event()
    cancel.set()
    result = await measure(upstream_client, cancel=cancel)
    assert outcomes(result) == [(PROBE_START_TOKENS, "cancelled")]
    assert result["steps"][0]["detail"].startswith("not sent:")
    assert result["steps"][0]["seconds"] == 0.0


async def test_the_steps_are_published_as_they_land(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """``on_step`` sees the size in flight before each send and the steps so
    far after each landing; the last call carries every step and no size."""
    fake.max_context_tokens = 40000
    calls: list[tuple[list[tuple[int, str]], int | None]] = []
    result = await measure(
        upstream_client,
        on_step=lambda steps, current: calls.append(
            ([(s["tokens"], s["outcome"]) for s in steps], current)
        ),
    )
    expected: list[tuple[list[tuple[int, str]], int | None]] = []
    for index, (tokens, _) in enumerate(WINDOW_40K_STEPS):
        expected.append((WINDOW_40K_STEPS[:index], tokens))
        expected.append((WINDOW_40K_STEPS[: index + 1], None))
    expected.append((WINDOW_40K_STEPS, None))
    assert calls == expected
    assert outcomes(result) == WINDOW_40K_STEPS


async def test_httpx_timeout_and_router_504_are_timed_out(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.script_stream(["never"], timeout_after=0)  # ReadTimeout before the first frame
    result = await measure(upstream_client)
    assert outcomes(result) == [(PROBE_START_TOKENS, "timed out")]
    assert result["steps"][0]["detail"].startswith("timed out:")
    assert result["inconclusive"] is True
    assert result["stopped_early"] is True

    fake.fail_status = 504
    fake.fail_body = {"error": {"code": "upstream_timeout", "message": "no headers in time"}}
    result = await measure(upstream_client)
    assert outcomes(result) == [(PROBE_START_TOKENS, "timed out")]
    assert result["steps"][0]["detail"].startswith("HTTP 504")
    assert result["inconclusive"] is True
    assert result["proposed_context_length"] is None


async def test_unreachable_and_5xx_are_errors_that_stop_the_run(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.down = True
    result = await measure(upstream_client)
    assert outcomes(result) == [(PROBE_START_TOKENS, "error")]
    assert result["steps"][0]["detail"].startswith("unreachable:")
    assert result["inconclusive"] is True and result["proposed_context_length"] is None

    fake.down = False
    fake.fail_status = 500
    result = await measure(upstream_client)
    assert outcomes(result) == [(PROBE_START_TOKENS, "error")]
    assert result["steps"][0]["detail"].startswith("HTTP 500")
    assert result["inconclusive"] is True


async def test_a_bug_inside_a_probe_is_an_error_step_not_an_exception() -> None:
    class Erratic(FakeOpenAI):
        def _handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/v1/chat/completions"):
                raise RuntimeError("boom")
            return super()._handle(request)

    fake = Erratic(models=["test-model"])
    async with make_client(make_settings(Path("/tmp/unused")), transport=fake.transport) as c:
        result = await measure(c)
    assert outcomes(result) == [(PROBE_START_TOKENS, "error")]
    assert result["steps"][0]["detail"] == "unexpected error: RuntimeError"
    assert "boom" not in json.dumps(result)


async def test_a_probe_slower_than_the_old_bound_still_completes(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """The clock jumps 700 s per reading — longer than the ten-minute bound
    the probe used to arm — and every step still lands: after headers the
    wait is the prefill, and only Cancel ends it."""
    fake.max_context_tokens = 40000
    ticks = itertools.count(0.0, 700.0)
    result = await measure(upstream_client, clock=lambda: next(ticks))
    assert outcomes(result) == WINDOW_40K_STEPS
    assert result["stopped_early"] is False
    assert all(step["seconds"] == 700.0 for step in result["steps"])


async def test_reasoning_is_off_and_the_endpoints_cap_name_rides_the_probe(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """The window is the engine's, not the level's: a dial (no off level) is
    probed plain, a switch defaulted to on is probed with its OFF fragment."""
    result = await measure(
        upstream_client,
        endpoint=endpoint_row(output_cap_param="max_completion_tokens"),
        existing=model_row("dial_reasoning_effort"),
    )
    assert result["proposed_context_length"] == PROBE_START_TOKENS
    [body] = probe_bodies(fake)
    assert "reasoning_effort" not in body  # a dial has no off: plain
    assert body["max_completion_tokens"] == PROBE_OUTPUT_CAP
    assert "max_tokens" not in body

    result = await measure(
        upstream_client, existing=model_row("switch_enable_thinking", reasoning_default="on")
    )
    assert probe_bodies(fake)[-1]["chat_template_kwargs"] == {"enable_thinking": False}


async def test_result_and_logs_carry_no_prompt_text(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    fake.max_context_tokens = 40000
    with caplog.at_level(logging.INFO, logger="bungalow"):
        result = await measure(upstream_client)
    prompt = probe_bodies(fake)[0]["messages"][0]["content"]
    needle = prompt[len(NEEDLE_PREFIX) :].split(".", 1)[0]
    serialized = json.dumps(result)
    for text in (needle, NEEDLE_PREFIX, INSTRUCTION.strip(), "the old road"):
        assert text not in serialized
    lines = [r.getMessage() for r in caplog.records if r.name.startswith("bungalow")]
    probe_lines = [line for line in lines if line.startswith("context_probe ")]
    assert len(probe_lines) == 1
    assert "endpoint=ep1" in probe_lines[0] and "model=test-model" in probe_lines[0]
    assert "steps=9" in probe_lines[0] and "proposed=36864" in probe_lines[0]
    assert "accepted=2 rejected=7" in probe_lines[0]
    assert "stopped_early=False" in probe_lines[0]
    joined = "\n".join(lines)
    for text in (needle, NEEDLE_PREFIX, "the old road", "secret"):
        assert text not in joined


# --- the route -------------------------------------------------------------------


def probe_url(model: str = "test-model", endpoint_id: str = "ep-1") -> str:
    return f"/api/admin/endpoints/{endpoint_id}/models/{model}/measure-context"


def cancel_url(model: str = "test-model", endpoint_id: str = "ep-1") -> str:
    return probe_url(model, endpoint_id) + "/cancel"


async def landed(client: httpx.AsyncClient, url: str) -> dict[str, Any]:
    """Poll the GET until the run the POST started has stored its result."""
    for _ in range(400):
        state = (await client.get(url, headers=as_admin())).json()
        if not state["running"]:
            assert state["progress"] is None
            assert state["result"] is not None, "the run ended without storing a result"
            return state["result"]
        await asyncio.sleep(0.01)
    raise AssertionError("the probe never landed")


async def table_snapshot(app: FastAPI, table: str) -> list[dict[str, Any]]:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute(f"SELECT * FROM {table} ORDER BY rowid")
        return [dict(row) for row in await cursor.fetchall()]
    finally:
        await db.close()


async def test_route_starts_a_run_that_lands_and_writes_nothing(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app, context_length=8192)
    await client.post(
        "/api/admin/endpoints/ep-1/models/test-model/wizard", headers=as_admin() | JSON
    )  # a stored run to hold still
    fake_openai.max_context_tokens = 40000
    before = (await table_snapshot(app, "model_settings"), await table_snapshot(app, "wizard_runs"))
    assert before[1], "the wizard run was stored"
    response = await client.post(probe_url(), headers=as_admin() | JSON)
    assert response.status_code == 202, response.text
    started = response.json()
    assert started["running"] is True and isinstance(started["started_at"], str)
    result = await landed(client, probe_url())
    assert result["proposed_context_length"] == 36864
    assert result["source"] == "usage"
    assert result["stopped_early"] is False
    assert [(s["tokens"], s["outcome"]) for s in result["steps"]] == WINDOW_40K_STEPS
    after = (await table_snapshot(app, "model_settings"), await table_snapshot(app, "wizard_runs"))
    assert after == before
    assert after[0][0]["context_length"] == 8192  # the proposal is the admin's to confirm
    assert PROGRESS_KEY_SUFFIX not in json.dumps(list(map(str, app.state.wizard_progress)))
    assert app.state.probe_runs == {}


async def test_route_runs_for_a_row_less_model_and_ids_with_slashes(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    fake_openai.models = ["test-model", "org/model"]
    for spelling in ("org%2Fmodel", "org/model"):
        response = await client.post(probe_url(model=spelling), headers=as_admin() | JSON)
        assert response.status_code == 202, (spelling, response.text)
        result = await landed(client, probe_url(model=spelling))
        assert result["proposed_context_length"] == PROBE_START_TOKENS
        assert fake_openai.completion_bodies()[-1]["model"] == "org/model"
    assert await table_snapshot(app, "wizard_runs") == []
    assert [row["model"] for row in await table_snapshot(app, "model_settings")] == ["test-model"]


async def test_route_409_while_a_wizard_run_is_in_flight(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wizard and the probe share ``app.state.wizard_progress``: a probe
    asked for while the wizard measures the same model is refused before it
    sends anything, and works once the run is over."""
    await seed_model(app)
    reached = asyncio.Event()
    release = asyncio.Event()

    async def gated_reachability(self: Any) -> bool:
        reached.set()
        await release.wait()
        self.steps["reachability"] = wizard_module.Step("reachability", "fail", "gated")
        return False

    monkeypatch.setattr(wizard_module._Run, "_reachability", gated_reachability)
    wizard_url = "/api/admin/endpoints/ep-1/models/test-model/wizard"
    run = asyncio.create_task(client.post(wizard_url, headers=as_admin() | JSON))
    try:
        await asyncio.wait_for(reached.wait(), 5)
        response = await client.post(probe_url(), headers=as_admin() | JSON)
        assert response.status_code == 409, response.text
        assert response.json() == {"detail": {"error": "already_running"}}
        assert probe_bodies(fake_openai) == []
        # Another model on the endpoint is not blocked.
        response = await client.post(probe_url(model="other"), headers=as_admin() | JSON)
        assert response.status_code == 202
        await landed(client, probe_url(model="other"))
    finally:
        release.set()
    assert (await run).status_code == 200
    response = await client.post(probe_url(), headers=as_admin() | JSON)
    assert response.status_code == 202
    await landed(client, probe_url())


async def test_route_409_while_another_probe_is_in_flight(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app)
    reached = asyncio.Event()
    release = asyncio.Event()
    real_probe_stream = contextprobe.probe_stream

    async def gated_probe_stream(*args: Any, **kwargs: Any) -> dict[str, Any]:
        reached.set()
        await release.wait()
        return await real_probe_stream(*args, **kwargs)

    monkeypatch.setattr(contextprobe, "probe_stream", gated_probe_stream)
    assert (await client.post(probe_url(), headers=as_admin() | JSON)).status_code == 202
    try:
        await asyncio.wait_for(reached.wait(), 5)
        assert ("ep-1", "test-model", PROGRESS_KEY_SUFFIX) in app.state.wizard_progress
        response = await client.post(probe_url(), headers=as_admin() | JSON)
        assert response.status_code == 409
        assert response.json()["detail"] == {"error": "already_running"}
        # The wizard's progress GET reads its own key only: no run to report.
        response = await client.get(
            "/api/admin/endpoints/ep-1/models/test-model/wizard", headers=as_admin()
        )
        progress = response.json()
        assert progress["running"] is False and progress["steps"] == []
    finally:
        release.set()
    result = await landed(client, probe_url())
    assert result["proposed_context_length"] == PROBE_START_TOKENS
    assert ("ep-1", "test-model", PROGRESS_KEY_SUFFIX) not in app.state.wizard_progress


async def test_route_get_carries_the_live_steps_and_the_size_in_flight(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While running, the GET reports the steps landed so far and what is being
    sent now, with when it went out — what the page lists live."""
    await seed_model(app)
    reached = asyncio.Event()
    release = asyncio.Event()
    real_probe_stream = contextprobe.probe_stream

    async def gated_probe_stream(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if est_prompt_tokens(args[2]) == PROBE_START_TOKENS // 2:
            reached.set()
            await release.wait()
        return await real_probe_stream(*args, **kwargs)

    monkeypatch.setattr(contextprobe, "probe_stream", gated_probe_stream)
    fake_openai.max_context_tokens = 40000
    assert (await client.post(probe_url(), headers=as_admin() | JSON)).status_code == 202
    try:
        await asyncio.wait_for(reached.wait(), 5)
        state = (await client.get(probe_url(), headers=as_admin())).json()
        assert state["running"] is True and state["result"] is None
        progress = state["progress"]
        assert [(s["tokens"], s["outcome"]) for s in progress["steps"]] == [
            (PROBE_START_TOKENS, "rejected")
        ]
        assert progress["current"]["tokens"] == PROBE_START_TOKENS // 2
        assert isinstance(progress["current"]["since"], str)
        assert progress["current"]["since"] >= state["started_at"]
    finally:
        release.set()
    result = await landed(client, probe_url())
    assert [(s["tokens"], s["outcome"]) for s in result["steps"]] == WINDOW_40K_STEPS


async def test_route_cancel_stops_the_run_and_keeps_what_it_measured(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancel while the climb's first probe prefills: 202, the parked request
    is closed, the run lands with the descent's acceptance proposed and marked
    stopped early, the claim is released, and a new run may start."""
    await seed_model(app)
    reached = asyncio.Event()
    real_probe_stream = contextprobe.probe_stream

    async def parking_stream(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if est_prompt_tokens(args[2]) == 49152:
            reached.set()
            await asyncio.sleep(60)
        return await real_probe_stream(*args, **kwargs)

    monkeypatch.setattr(contextprobe, "probe_stream", parking_stream)
    fake_openai.max_context_tokens = 40000
    # Nothing to stop yet.
    response = await client.post(cancel_url(), headers=as_admin() | JSON)
    assert response.status_code == 404
    assert response.json() == {"detail": {"error": "not_running"}}
    assert (await client.post(probe_url(), headers=as_admin() | JSON)).status_code == 202
    await asyncio.wait_for(reached.wait(), 5)
    response = await client.post(cancel_url(), headers=as_admin() | JSON)
    assert response.status_code == 202, response.text
    assert response.json() == {"cancelling": True}
    result = await landed(client, probe_url())
    assert [(s["tokens"], s["outcome"]) for s in result["steps"]] == WINDOW_40K_STEPS[:6] + [
        (49152, "cancelled")
    ]
    assert result["proposed_context_length"] == 32768
    assert result["stopped_early"] is True and result["inconclusive"] is False
    assert (await client.get(probe_url(), headers=as_admin())).json()["result"] == result
    assert app.state.probe_runs == {} and app.state.wizard_progress == {}
    # A second cancel finds nothing; the model can be probed again.
    assert (await client.post(cancel_url(), headers=as_admin() | JSON)).status_code == 404
    monkeypatch.setattr(contextprobe, "probe_stream", real_probe_stream)
    assert (await client.post(probe_url(), headers=as_admin() | JSON)).status_code == 202
    assert (await landed(client, probe_url()))["stopped_early"] is False
    # Gated like the POST.
    headers = as_admin() | JSON
    assert (await client.post(cancel_url(endpoint_id="nope"), headers=headers)).status_code == 404
    assert (await client.post(cancel_url(model=""), headers=headers)).status_code == 422
    assert (await client.post(cancel_url(), headers=as_user("bob") | JSON)).status_code == 403
    # The CSRF rule: a cancel without the JSON content type is refused like any mutation.
    assert (await client.post(cancel_url(), headers=as_admin())).status_code == 415


async def test_route_404_422_and_403(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    response = await client.post(probe_url(endpoint_id="nope"), headers=as_admin() | JSON)
    assert response.status_code == 404
    response = await client.post(probe_url(model=""), headers=as_admin() | JSON)
    assert response.status_code == 422
    response = await client.post(probe_url(), headers=as_user("bob") | JSON)
    assert response.status_code == 403
    assert fake_openai.requests == []  # nothing was measured on anyone's behalf
    assert app.state.wizard_progress == {}


async def test_deleting_the_endpoint_stops_its_probe_and_stores_nothing(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An endpoint deleted under a running probe: the delete sets the run's
    cancel (no engine slot held for a whole prefill by a row that is gone),
    the run ends, nothing is stored, and the claim is released."""
    await seed_model(app)
    reached = asyncio.Event()
    real_probe_stream = contextprobe.probe_stream

    async def parking_stream(*args: Any, **kwargs: Any) -> dict[str, Any]:
        reached.set()
        await asyncio.sleep(60)
        return await real_probe_stream(*args, **kwargs)

    monkeypatch.setattr(contextprobe, "probe_stream", parking_stream)
    assert (await client.post(probe_url(), headers=as_admin() | JSON)).status_code == 202
    await asyncio.wait_for(reached.wait(), 5)
    key = ("ep-1", "test-model", PROGRESS_KEY_SUFFIX)
    assert key in app.state.probe_runs
    # The row-level delete refuses while conversations pin the endpoint; none do here.
    response = await client.delete("/api/admin/endpoints/ep-1", headers=as_admin() | JSON)
    assert response.status_code == 204
    for _ in range(200):
        if key not in app.state.probe_runs:
            break
        await asyncio.sleep(0.01)
    assert key not in app.state.probe_runs and key not in app.state.wizard_progress
    assert await table_snapshot(app, "context_probes") == []
    # Nothing left to cancel, and no endpoint: 404 either way.
    assert (await client.post(cancel_url(), headers=as_admin() | JSON)).status_code == 404


async def test_route_lands_a_result_on_upstream_misbehaviour(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    fake_openai.down = True
    assert (await client.post(probe_url(), headers=as_admin() | JSON)).status_code == 202
    result = await landed(client, probe_url())
    assert [s["outcome"] for s in result["steps"]] == ["error"]
    assert result["inconclusive"] is True and result["proposed_context_length"] is None
    assert result["stopped_early"] is True

    fake_openai.down = False
    fake_openai.truncate_head = True
    assert (await client.post(probe_url(), headers=as_admin() | JSON)).status_code == 202
    result = await landed(client, probe_url())
    assert result["inconclusive"] is True
    assert {s["outcome"] for s in result["steps"]} == {"truncated"}


async def test_a_rejection_naming_an_absurd_number_is_just_a_rejection(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An endpoint whose 4xx line carries a thousands-of-digits number (an
    empty body and a long reason phrase does it) is a rejection like any
    other: nothing reads the wording, and the detail is excerpted."""

    async def rejecting(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise UpstreamRejected(400, "maximum context length is " + "9" * 5000)

    monkeypatch.setattr(contextprobe, "probe_stream", rejecting)
    await seed_model(app)
    assert (await client.post(probe_url(), headers=as_admin() | JSON)).status_code == 202
    result = await landed(client, probe_url())
    assert {s["outcome"] for s in result["steps"]} == {"rejected"}
    assert result["inconclusive"] is True
    assert all(len(s["detail"]) < 300 for s in result["steps"])


async def test_wizard_route_409s_while_a_probe_is_in_flight(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mirror of the probe's refusal: the registry is shared, so a wizard
    asked for from a second tab while the probe prefills a full window is
    refused before it sends anything."""
    await seed_model(app)
    reached = asyncio.Event()
    release = asyncio.Event()
    real_probe_stream = contextprobe.probe_stream

    async def gated_probe_stream(*args: Any, **kwargs: Any) -> dict[str, Any]:
        reached.set()
        await release.wait()
        return await real_probe_stream(*args, **kwargs)

    monkeypatch.setattr(contextprobe, "probe_stream", gated_probe_stream)
    wizard_url = "/api/admin/endpoints/ep-1/models/test-model/wizard"
    assert (await client.post(probe_url(), headers=as_admin() | JSON)).status_code == 202
    try:
        await asyncio.wait_for(reached.wait(), 5)
        sent = len(fake_openai.requests)
        response = await client.post(wizard_url, headers=as_admin() | JSON)
        assert response.status_code == 409, response.text
        assert response.json() == {"detail": {"error": "already_running"}}
        assert len(fake_openai.requests) == sent  # the wizard sent nothing
        # Another model on the endpoint is not blocked.
        other = "/api/admin/endpoints/ep-1/models/other/wizard"
        assert (await client.post(other, headers=as_admin() | JSON)).status_code == 200
    finally:
        release.set()
    await landed(client, probe_url())
    assert (await client.post(wizard_url, headers=as_admin() | JSON)).status_code == 200


async def test_a_second_wizard_run_on_one_model_is_refused(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One claim per (endpoint, model): a second run would clobber the first's
    progress entry and pop the key for both."""
    await seed_model(app)
    reached = asyncio.Event()
    release = asyncio.Event()

    async def gated_reachability(self: Any) -> bool:
        reached.set()
        await release.wait()
        self.steps["reachability"] = wizard_module.Step("reachability", "fail", "gated")
        return False

    monkeypatch.setattr(wizard_module._Run, "_reachability", gated_reachability)
    wizard_url = "/api/admin/endpoints/ep-1/models/test-model/wizard"
    run = asyncio.create_task(client.post(wizard_url, headers=as_admin() | JSON))
    try:
        await asyncio.wait_for(reached.wait(), 5)
        response = await client.post(wizard_url, headers=as_admin() | JSON)
        assert response.status_code == 409
        assert response.json() == {"detail": {"error": "already_running"}}
    finally:
        release.set()
    assert (await run).status_code == 200
    assert app.state.wizard_progress == {}
