"""M4 context-length probe: the pure search (descend, bisect, stop rules), the
prompt (needle first, sized by the ratio), the engine-hint parser, the runner
against the fake's window/truncation/delay knobs — every outcome and what it
does to the search — the bounds (per probe and per run), reasoning off and
the endpoint's cap name riding each probe, no prompt text in the result or the
logs; and the route — 409 in BOTH directions against the wizard and another
probe sharing ``app.state.wizard_progress``, never writing ``model_settings``
or ``wizard_runs``, 404/422/403, 200 on upstream misbehaviour.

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
    BISECTION_MAX_STEPS,
    CHARS_PER_TOKEN,
    ENGINE_HINT_MAX,
    INSTRUCTION,
    NEEDLE_PREFIX,
    PROBE_FLOOR_TOKENS,
    PROBE_OUTPUT_CAP,
    PROBE_REQUEST_TIMEOUT_S,
    PROBE_RUN_TIMEOUT_S,
    PROBE_START_TOKENS,
    PROGRESS_KEY_SUFFIX,
    Search,
    build_prompt,
    engine_hint,
    make_needle,
    measure_context,
)
from bungalow.db import connect, db_path
from bungalow.upstream import UpstreamRejected, est_prompt_tokens, make_client

JSON = {"Content-Type": "application/json"}
# Sizes the descent visits, 2**20 down to the floor.
DESCENT = [PROBE_START_TOKENS >> i for i in range(11)]
# What a 40 000-token window yields: five rejections, 32768 accepted, then
# bisection to within the 1024 resolution.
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
    (38912, "accepted"),
    (39936, "accepted"),
]
# With the fake's rejection naming the limit (its default), the run stops at the
# first 200 at >= half of it: 32768 >= 20000, so the descent's six steps.
WINDOW_40K_ENGINE_STEPS = WINDOW_40K_STEPS[:6]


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
        "largest_accepted",
        "engine_hint",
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
    assert PROBE_REQUEST_TIMEOUT_S == 600.0
    assert PROBE_RUN_TIMEOUT_S == 1200.0
    assert BISECTION_MAX_STEPS == 6
    assert CHARS_PER_TOKEN == 4
    assert PROGRESS_KEY_SUFFIX == "measure-context"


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


def test_search_descends_halving_then_bisects_once() -> None:
    """The 40k oracle, step by step; the bisection stops once the bracket is
    within max(1024, accepted // 64)."""
    search = Search()
    visited: list[int] = []
    while (size := search.next_size()) is not None:
        visited.append(size)
        search.record(size, size <= 40000)
    assert visited == [tokens for tokens, _ in WINDOW_40K_STEPS]
    assert (search.accepted, search.rejected) == (39936, 40960)


def test_search_stop_rules() -> None:
    # The start accepted: nothing above it to bracket.
    search = Search()
    search.record(search.next_size() or 0, True)
    assert search.accepted == PROBE_START_TOKENS and search.next_size() is None
    # Every size down to the floor rejected: the descent ends, nothing accepted.
    search = Search()
    sizes: list[int] = []
    while (size := search.next_size()) is not None:
        sizes.append(size)
        search.record(size, False)
    assert sizes == DESCENT and search.accepted is None
    # A wide bracket bisects at most BISECTION_MAX_STEPS times (a safety net:
    # with a power-of-two start the 1/64 resolution lands at the same step).
    search = Search(max_bisection_steps=2)
    search.record(2**20, False)
    search.record(2**19, True)
    assert search.next_size() == 3 * 2**18
    search.record(3 * 2**18, False)
    assert search.next_size() == 5 * 2**17
    search.record(5 * 2**17, True)
    assert search.bisection_steps == 2 and search.next_size() is None
    # The lo // 64 resolution: at 2**19 accepted the bracket needs six halvings.
    search = Search()
    search.record(2**20, False)
    search.record(2**19, True)
    steps = 0
    while (size := search.next_size()) is not None:
        search.record(size, size < 2**19 + 2**18)
        steps += 1
    assert steps == 6
    assert search.rejected is not None and search.rejected - (search.accepted or 0) <= 2**19 // 64


def test_engine_hint_parses_both_engine_wordings() -> None:
    assert (
        engine_hint(
            "This model's maximum context length is 40000 tokens. However, you requested "
            "45000 tokens (44984 in the messages, 16 in the completion)."
        )
        == 40000
    )
    assert engine_hint("request exceeds the available context size (32768 tokens)") == 32768
    assert (
        engine_hint(
            "the request exceeds the available context size. try increasing the context size "
            "or enable context shift"
        )
        is None
    )
    assert engine_hint("Bad Request") is None
    assert engine_hint("") is None


def test_engine_hint_refuses_an_implausible_number() -> None:
    """The detail is an UPSTREAM's text: a digit run long enough to trip
    Python's int()-conversion limit (a 500 from a route that promises 200) or
    to reach the browser as JSON Infinity is not a window."""
    assert engine_hint("This model's maximum context length is " + "1" * 5000) is None
    assert engine_hint(f"maximum context length is {ENGINE_HINT_MAX + 1} tokens") is None
    assert engine_hint(f"maximum context length is {ENGINE_HINT_MAX} tokens") == ENGINE_HINT_MAX
    assert engine_hint("context size (0 tokens)") is None


# --- the runner -------------------------------------------------------------------


async def test_search_against_a_40k_window(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Rejections down to the first acceptance; the engine named its window in
    the rejection, and 32768 >= 40000 // 2 confirms the statement is about this
    model, so the run stops there and proposes the stated 40000 (no bisection)."""
    fake.max_context_tokens = 40000
    result = await measure(upstream_client)
    assert outcomes(result) == WINDOW_40K_ENGINE_STEPS
    assert result["proposed_context_length"] == 40000
    assert result["source"] == "engine"
    assert result["largest_accepted"] == 32768
    assert result["engine_hint"] == 40000
    assert result["inconclusive"] is False
    assert result["note"] is None
    for step in result["steps"]:
        if step["outcome"] == "rejected":
            assert step["prompt_tokens"] is None
            assert step["detail"].startswith("HTTP 400 — ")
            assert "maximum context length is 40000" in step["detail"]
        else:
            assert step["prompt_tokens"] == step["tokens"]  # the fake counts chars // 4
            assert "accepted" in step["detail"]
    bodies = probe_bodies(fake)
    assert [b["max_tokens"] for b in bodies] == [PROBE_OUTPUT_CAP] * len(WINDOW_40K_ENGINE_STEPS)
    needles = set()
    for body, (tokens, _) in zip(bodies, WINDOW_40K_ENGINE_STEPS, strict=True):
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
    fake.context_error_names_limit = False  # no hint: the needle search decides
    fake.stream_usage = False
    result = await measure(upstream_client)
    assert outcomes(result) == WINDOW_40K_STEPS
    assert result["proposed_context_length"] == 39936
    assert result["source"] == "estimate"
    assert result["engine_hint"] is None
    assert all(s["prompt_tokens"] is None for s in result["steps"])
    assert "nominal estimate" in result["steps"][-1]["detail"]


async def test_the_proposal_is_the_engines_count_not_the_nominal_size(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """The fake's usage normally equals the nominal size (it counts chars //
    4), so proposing the wrong one would pass the window test; an engine
    whose tokenizer counts differently tells the two apart."""
    fake.max_context_tokens = 40000
    fake.context_error_names_limit = False  # no hint: the needle search decides
    fake.usage_extra = {"prompt_tokens": 37001}
    result = await measure(upstream_client)
    assert outcomes(result) == WINDOW_40K_STEPS
    assert result["largest_accepted"] == 39936  # the nominal size, kept apart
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
    assert result["engine_hint"] is None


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
    assert result["largest_accepted"] is None
    assert all("without the needle" in s["detail"] for s in result["steps"])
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
    assert result["engine_hint"] == 500


async def test_truncation_above_the_window_brackets_it_like_a_rejection() -> None:
    """A context-shifting engine: over the window it answers without the
    needle, under it the echo — the search treats the former as too large
    and still lands on the window."""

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
    assert outcomes(result) == [
        (tokens, "truncated" if outcome == "rejected" else outcome)
        for tokens, outcome in WINDOW_40K_STEPS
    ]
    assert result["proposed_context_length"] == 39936
    assert result["source"] == "usage"
    assert result["inconclusive"] is False
    assert result["engine_hint"] is None
    assert "cannot recall" in result["note"]  # the ambiguity is stated, not hidden


async def test_engine_stated_limit_outranks_a_fading_recall(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Measured on a 262k model: the engine took 200k-token prompts but the
    needle stopped coming back from ~150k. The rejection named the window, so
    the first 200 at >= half of it — here WITHOUT the needle — proposes the
    stated limit and turns the missing word into a recall note."""
    fake.max_context_tokens = 40000
    fake.recall_limit_tokens = 20000
    result = await measure(upstream_client)
    assert outcomes(result) == WINDOW_40K_ENGINE_STEPS[:5] + [(32768, "truncated")]
    assert result["proposed_context_length"] == 40000
    assert result["source"] == "engine"
    assert result["inconclusive"] is False
    assert result["largest_accepted"] is None
    assert "32768-token prompt without recalling" in result["note"]
    assert "40000" in result["note"]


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


async def test_timeout_at_the_first_probe_stops_the_run(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Headers arrive, the first chunk does not: the probe's bound trips,
    the run stops, nothing else is sent — a timeout says nothing about size."""
    fake.first_chunk_delay_s = 5.0
    started = asyncio.get_running_loop().time()
    result = await measure(upstream_client, request_timeout_s=0.05)
    elapsed = asyncio.get_running_loop().time() - started
    assert outcomes(result) == [(PROBE_START_TOKENS, "timed out")]
    assert "0.05 s" in result["steps"][0]["detail"]
    assert result["inconclusive"] is True
    assert result["proposed_context_length"] is None
    assert result["source"] is None
    assert len(probe_bodies(fake)) == 1
    assert elapsed < 2.0


async def test_httpx_timeout_and_router_504_are_timed_out(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.script_stream(["never"], timeout_after=0)  # ReadTimeout before the first frame
    result = await measure(upstream_client)
    assert outcomes(result) == [(PROBE_START_TOKENS, "timed out")]
    assert result["steps"][0]["detail"].startswith("timed out:")
    assert result["inconclusive"] is True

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


async def test_run_bound_stops_between_probes(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """The clock jumps 700 s per reading: the first probe fits the budget,
    the second finds it spent and is recorded as timed out, not sent."""
    fake.max_context_tokens = 40000
    ticks = itertools.count(0.0, 700.0)
    result = await measure(upstream_client, clock=lambda: next(ticks))
    assert outcomes(result) == [
        (PROBE_START_TOKENS, "rejected"),
        (PROBE_START_TOKENS // 2, "timed out"),
    ]
    assert result["steps"][1]["detail"].startswith("not sent:")
    assert f"{PROBE_RUN_TIMEOUT_S:g} s" in result["steps"][1]["detail"]
    assert result["steps"][1]["seconds"] == 0.0
    assert result["inconclusive"] is True
    assert result["proposed_context_length"] is None
    assert result["engine_hint"] == 40000
    assert len(probe_bodies(fake)) == 1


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
    assert "steps=6" in probe_lines[0] and "proposed=40000" in probe_lines[0]
    assert "accepted=1 rejected=5" in probe_lines[0]
    joined = "\n".join(lines)
    for text in (needle, NEEDLE_PREFIX, "the old road", "secret"):
        assert text not in joined


# --- the route -------------------------------------------------------------------


def probe_url(model: str = "test-model", endpoint_id: str = "ep-1") -> str:
    return f"/api/admin/endpoints/{endpoint_id}/models/{model}/measure-context"


async def table_snapshot(app: FastAPI, table: str) -> list[dict[str, Any]]:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute(f"SELECT * FROM {table} ORDER BY rowid")
        return [dict(row) for row in await cursor.fetchall()]
    finally:
        await db.close()


async def test_route_returns_the_result_and_writes_nothing(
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
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["proposed_context_length"] == 40000
    assert result["source"] == "engine"
    assert [(s["tokens"], s["outcome"]) for s in result["steps"]] == WINDOW_40K_ENGINE_STEPS
    after = (await table_snapshot(app, "model_settings"), await table_snapshot(app, "wizard_runs"))
    assert after == before
    assert after[0][0]["context_length"] == 8192  # the proposal is the admin's to confirm
    assert PROGRESS_KEY_SUFFIX not in json.dumps(list(map(str, app.state.wizard_progress)))


async def test_route_runs_for_a_row_less_model_and_ids_with_slashes(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    fake_openai.models = ["test-model", "org/model"]
    for spelling in ("org%2Fmodel", "org/model"):
        response = await client.post(probe_url(model=spelling), headers=as_admin() | JSON)
        assert response.status_code == 200, (spelling, response.text)
        assert response.json()["proposed_context_length"] == PROBE_START_TOKENS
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
        assert response.status_code == 200
    finally:
        release.set()
    assert (await run).status_code == 200
    response = await client.post(probe_url(), headers=as_admin() | JSON)
    assert response.status_code == 200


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
    first = asyncio.create_task(client.post(probe_url(), headers=as_admin() | JSON))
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
    response = await first
    assert response.status_code == 200
    assert response.json()["proposed_context_length"] == PROBE_START_TOKENS
    assert ("ep-1", "test-model", PROGRESS_KEY_SUFFIX) not in app.state.wizard_progress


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


async def test_route_is_200_on_upstream_misbehaviour(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    fake_openai.down = True
    response = await client.post(probe_url(), headers=as_admin() | JSON)
    assert response.status_code == 200
    result = response.json()
    assert [s["outcome"] for s in result["steps"]] == ["error"]
    assert result["inconclusive"] is True and result["proposed_context_length"] is None

    fake_openai.down = False
    fake_openai.truncate_head = True
    response = await client.post(probe_url(), headers=as_admin() | JSON)
    assert response.status_code == 200
    assert response.json()["inconclusive"] is True
    assert {s["outcome"] for s in response.json()["steps"]} == {"truncated"}


async def test_route_is_200_when_a_rejection_names_an_absurd_number(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An endpoint whose 4xx line carries a thousands-of-digits number (an
    empty body and a long reason phrase does it) is still a rejection: no hint,
    and the route keeps its 200."""

    async def rejecting(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise UpstreamRejected(400, "maximum context length is " + "9" * 5000)

    monkeypatch.setattr(contextprobe, "probe_stream", rejecting)
    await seed_model(app)
    response = await client.post(probe_url(), headers=as_admin() | JSON)
    assert response.status_code == 200, response.text
    result = response.json()
    assert {s["outcome"] for s in result["steps"]} == {"rejected"}
    assert result["engine_hint"] is None
    assert result["inconclusive"] is True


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
    probe = asyncio.create_task(client.post(probe_url(), headers=as_admin() | JSON))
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
    assert (await probe).status_code == 200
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
