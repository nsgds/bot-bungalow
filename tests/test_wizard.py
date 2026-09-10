"""M3.5 configuration wizard: the seven steps against the fake's scripted
reasoning policy — the ordered shape classification (switch / dial / none /
always-on / unclassified, a rejected form, the warm-repeat rule, one- and
two-sided saturation with the double-cap retry, the qwen3.8 both-match case)
and the replay decision, both pinned to the MEASURED per-model series
(gemma, qwen3.6, qwen3.8, a replaying dial model, gpt-oss); the cap-name and usage flags; the
reachability step's fail / inconclusive split (M4: a timed-out or 504/502
listing is inconclusive, never a dead model); the bounds (per-request
timeout, never-raise); the report carrying no model output; and the route —
persistence in ``wizard_runs`` (a report-only run keeping the previous
proposal), the derived badge's verified / partial / unverified states,
row-less models, 404/403, never 500, metadata-only logs.

Unit tests call ``run_wizard`` directly with a MockTransport-backed client;
route tests go through the app.
"""

import asyncio
import base64
import io
import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import as_admin, as_user, make_settings, seed_model
from fake_openai import FakeOpenAI, ReasoningPolicy, Reject
from fastapi import FastAPI
from PIL import Image

from bungalow import reasoning, upstream
from bungalow import wizard as wizard_module
from bungalow.db import connect, db_path
from bungalow.upstream import make_client
from bungalow.wizard import (
    CAP_PROBE_TOKENS,
    CAP_PROMPT,
    DETAIL_EXCERPT_CHARS,
    FORMS,
    IMAGE_SIZE,
    PNG_1X1_DATA_URL,
    REPLAY_PROMPTS,
    REQUEST_TIMEOUT_S,
    SHAPE_PROMPT,
    STEP_IDS,
    USAGE_PROMPT,
    VISION_PROMPT,
    WIZARD_OUTPUT_CAP,
    Sample,
    classify_matrix,
    image_data_url,
    names_colour,
    replay_verdict,
    run_wizard,
)

JSON = {"Content-Type": "application/json"}
COUNTING = ", ".join(str(n) for n in range(1, 101))
SWITCH_OFF = FORMS["off"]
SWITCH_ON = FORMS["on"]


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


def policy(
    forms: dict[str, Any],
    *,
    channel: str = "reasoning",
    series: dict[str, Any] | None = None,
    sees_images: bool = True,
) -> ReasoningPolicy:
    return ReasoningPolicy(
        forms=forms,
        channel=channel,
        series=series,
        series_prompts=frozenset(REPLAY_PROMPTS),
        content_by_prompt={CAP_PROMPT: COUNTING},
        sees_images=sees_images,
    )


# Reasoning lengths recorded from five real models, as the wizard's cap sees them:
# (cold, warm) reasoning chars per form; a length above the 1024-token cap's
# 4096 chars saturates. Replay series are the measured cold/warm lists.
GEMMA = policy(
    {
        "plain": (0, 0),
        "on": (538, 752),
        "off": (0, 0),
        "low": (5000, 5000),  # saturated on both repeats
        "medium": (750, 750),
        "high": (5000, 533),  # cold saturated, warm finished
    },
    series={
        "content_only": [(331, 201), (286, 312), (586, 298), (345, 294), (356, 355), (398, 376)],
        "resend": [(339, 306), (1034, 283), (417, 355), (563, 370), (340, 396), (304, 341)],
    },
)
QWEN36 = policy(
    {
        "plain": (775, 784),
        "on": (768, 745),
        "off": (0, 0),
        "low": (803, 784),
        "medium": (790, 790),
        "high": (784, 745),
    },
    series={
        "content_only": [(507, 507), (884, 767), (836, 865), (583, 558), (575, 578), (711, 725)],
        "resend": [(507, 507), (824, 601), (856, 865), (611, 558), (567, 567), (717, 676)],
    },
)
QWEN38 = policy(
    {
        "plain": (107, 107),
        "on": (107, 107),
        "off": (0, 0),
        "low": (85, 85),
        "medium": (95, 95),
        "high": (107, 107),
    },
    series={"content_only": [151, 106, 265, 272, 292, 183], "resend": [151, 99, 58, 52, 57, 52]},
)
REPLAY_DIAL = policy(
    {
        "plain": (372, 263),
        "on": (263, 263),
        "off": (263, 263),
        "low": (111, 111),
        "medium": (180, 180),
        "high": (263, 263),
    },
    channel="reasoning_content",
    series={"content_only": [(701, 785), 0, 0, 0, 0, 0], "resend": [785, 135, 101, 89, 61, 65]},
    sees_images=False,
)
GPT_OSS = policy(
    {
        "plain": (72, 72),
        "on": (72, 72),
        "off": (72, 72),
        "low": (39, 39),
        "medium": (72, 72),
        "high": (275, 275),
    },
    channel="reasoning_content",
    series={
        "content_only": [75, 99, 198, 276, 351, 351],
        "resend": [75, 99, 198, 276, 351, 351],
    },
)
# Full-run request budget: listing 1 + cap 2 + usage 2 + shape 12 + vision 4
# + replay 24.
FULL_RUN_REQUESTS = 45


@pytest.fixture
def fake() -> FakeOpenAI:
    return FakeOpenAI(models=["test-model", "other"])


@pytest.fixture
async def upstream_client(fake: FakeOpenAI) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client(make_settings(Path("/tmp/unused")), transport=fake.transport) as c:
        yield c


async def wizard(
    client: httpx.AsyncClient,
    *,
    existing: dict[str, Any] | None = None,
    endpoint: dict[str, Any] | None = None,
    model: str = "test-model",
    **kwargs: Any,
) -> dict[str, Any]:
    result = await run_wizard(endpoint or endpoint_row(), model, existing, client=client, **kwargs)
    assert [s["id"] for s in result["report"]["steps"]] == list(STEP_IDS)
    assert set(result) == {"ran_at", "report", "proposed", "unmeasured"}
    datetime.fromisoformat(result["ran_at"])
    return result


def steps(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["id"]: s for s in result["report"]["steps"]}


def statuses(result: dict[str, Any]) -> dict[str, str]:
    return {s["id"]: s["status"] for s in result["report"]["steps"]}


def outcomes(result: dict[str, Any]) -> dict[str, str]:
    matrix = steps(result)["shape"]["data"]["matrix"]
    return {form: entry["outcome"] for form, entry in matrix.items()}


def _samples(data: Any) -> list[dict[str, Any]]:
    """Every sample report nested anywhere in a step's ``data`` — the objects
    carrying the endpoint's own ``usage`` and ``finish_reason``."""
    found: list[dict[str, Any]] = []
    if isinstance(data, dict):
        if "outcome" in data and "chars" in data:
            found.append(data)
        for value in data.values():
            found.extend(_samples(value))
    elif isinstance(data, list):
        for value in data:
            found.extend(_samples(value))
    return found


def sample(outcome: str, chars: int = 0, **kwargs: Any) -> Sample:
    finish = kwargs.pop("finish_reason", "length" if outcome == "saturated" else "stop")
    return Sample(outcome, chars=chars, finish_reason=finish, **kwargs)  # type: ignore[arg-type]


def matrix(**forms: tuple[Sample, Sample] | Sample) -> dict[str, tuple[Sample, Sample]]:
    out: dict[str, tuple[Sample, Sample]] = {}
    for form in FORMS:
        value = forms.get(form, sample("absent"))
        out[form] = value if isinstance(value, tuple) else (value, value)
    return out


# --- fixtures of the wizard itself ------------------------------------------------


def test_contract_constants() -> None:
    assert STEP_IDS == (
        "reachability",
        "cap",
        "usage",
        "shape",
        "vision",
        "replay",
        "context_length",
    )
    assert WIZARD_OUTPUT_CAP == 1024
    assert REQUEST_TIMEOUT_S == 120.0
    assert CAP_PROBE_TOKENS == 10
    assert CAP_PROMPT.startswith("Count from 1 to 100")
    assert "47*89" in SHAPE_PROMPT
    assert USAGE_PROMPT == "Say OK"
    assert "colour" in VISION_PROMPT
    # Six DIFFERENT trivial questions.
    assert len(REPLAY_PROMPTS) == 6 and len(set(REPLAY_PROMPTS)) == 6
    assert all(p.startswith("Name one ") for p in REPLAY_PROMPTS)


def test_forms_are_the_catalogue_presets_fragments() -> None:
    """What the wizard measures is what a proposal sends: the forms are the
    switch and dial presets' own fragments, so wizard and catalogue cannot
    drift."""
    switch = reasoning.preset_values("switch_enable_thinking")["reasoning_fragments"]
    dial = reasoning.preset_values("dial_reasoning_effort")["reasoning_fragments"]
    assert FORMS["plain"] == {}
    assert FORMS["off"] == switch["off"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert FORMS["on"] == switch["on"] == {"chat_template_kwargs": {"enable_thinking": True}}
    for level in ("low", "medium", "high"):
        assert FORMS[level] == dial[level] == {"reasoning_effort": level}
    assert list(FORMS) == ["plain", "off", "on", "low", "medium", "high"]


def test_vision_images_are_real_solid_pngs() -> None:
    header, payload = PNG_1X1_DATA_URL.split(",", 1)
    assert header == "data:image/png;base64"
    assert Image.open(io.BytesIO(base64.b64decode(payload))).size == (1, 1)
    for rgb in ((220, 20, 20), (20, 20, 220)):
        header, payload = image_data_url(rgb).split(",", 1)
        assert header == "data:image/png;base64"
        image = Image.open(io.BytesIO(base64.b64decode(payload)))
        assert image.format == "PNG"
        assert image.size == (IMAGE_SIZE, IMAGE_SIZE) == (256, 256)
        assert image.convert("RGB").getpixel((128, 128)) == rgb


def test_colour_word_predicate() -> None:
    assert names_colour("Red.", "red")
    assert names_colour("The image is RED", "red")
    assert names_colour("blue\n", "blue")
    assert not names_colour("reddish", "red")
    assert not names_colour("White.", "red")
    assert not names_colour("", "blue")


# --- the measured models, end to end ---------------------------------------------


async def test_gemma_is_a_switch_starting_off(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Rule 2: enable_thinking=false yields nothing while true reasons; the
    plain request does not reason ⇒ default off. Its low effort level
    saturates on both repeats and high finishes only on the warm repeat —
    the one-sided case saturation is a named outcome for — and none of it
    triggers a retry: a measured off wins before any ordering."""
    fake.reasoning_policy = GEMMA
    result = await wizard(upstream_client, existing=model_row())
    assert statuses(result) == {
        "reachability": "pass",
        "cap": "pass",
        "usage": "pass",
        "shape": "pass",
        "vision": "pass",
        "replay": "pass",
        "context_length": "info",
    }
    assert outcomes(result) == {
        "plain": "absent",
        "off": "absent",
        "on": "present",
        "low": "saturated",
        "medium": "present",
        "high": "present",
    }
    shape = steps(result)["shape"]["data"]
    assert shape["matrix"]["high"]["cold"]["outcome"] == "saturated"
    assert shape["matrix"]["high"]["warm"]["chars"] == 533
    assert shape["matrix"]["on"] == {
        "fragment": SWITCH_ON,
        "cold": shape["matrix"]["on"]["cold"],
        "warm": shape["matrix"]["on"]["warm"],
        "outcome": "present",
    }
    assert (shape["matrix"]["on"]["cold"]["chars"], shape["matrix"]["on"]["warm"]["chars"]) == (
        538,
        752,
    )
    assert shape["retry"] is None
    assert shape["classification"]["rule"] == 2
    assert shape["classification"]["shape"] == "switch"
    assert shape["channel"] == "field"
    assert "switch" in steps(result)["shape"]["detail"]

    expected = reasoning.preset_values("switch_enable_thinking")  # default off, (c) as ON
    assert result["proposed"] == {**expected, "vision": True}
    assert result["unmeasured"] == []
    assert steps(result)["replay"]["data"]["verdict"] == "no effect"
    assert steps(result)["replay"]["data"]["C"] == [201, 312, 298, 294, 355, 376]
    # Turn 1's request is identical in both series, so R's turn 1 is C's warm
    # value; turns 2–6 are the measured resend series.
    assert steps(result)["replay"]["data"]["R"] == [201, 283, 355, 370, 396, 341]
    assert steps(result)["replay"]["data"]["cold"]["C"] == [331, 286, 586, 345, 356, 398]
    assert result["report"]["endpoint_flags"] == []
    assert "8192" in steps(result)["context_length"]["detail"]
    assert len(fake.requests) == FULL_RUN_REQUESTS

    # What went over the wire, in step order.
    bodies = fake.completion_bodies()
    assert fake.requests[0].url.path == "/v1/models"
    cap_a, cap_b = bodies[0], bodies[1]
    assert cap_a["max_tokens"] == CAP_PROBE_TOKENS and "max_completion_tokens" not in cap_a
    assert cap_b["max_completion_tokens"] == CAP_PROBE_TOKENS and "max_tokens" not in cap_b
    assert cap_a["messages"] == [{"role": "user", "content": CAP_PROMPT}]
    usage_a = bodies[2]
    assert usage_a["stream_options"] == {"include_usage": True}
    assert usage_a["max_tokens"] == WIZARD_OUTPUT_CAP
    shape_bodies = bodies[4:16]
    forms_sent = [
        {k: v for k, v in body.items() if k in ("chat_template_kwargs", "reasoning_effort")}
        for body in shape_bodies
    ]
    assert forms_sent == [fragment for fragment in FORMS.values() for _ in (0, 1)]
    shape_message = [{"role": "user", "content": SHAPE_PROMPT}]
    assert all(body["messages"] == shape_message for body in shape_bodies)
    assert all(body["stream"] is True and "stream_options" not in body for body in shape_bodies)
    vision_bodies = bodies[16:20]
    for body in vision_bodies:
        assert body["chat_template_kwargs"] == {"enable_thinking": False}  # the proposed OFF
        parts = body["messages"][0]["content"]
        assert parts[0] == {"type": "text", "text": VISION_PROMPT}
        assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
    replay_bodies = bodies[20:44]
    assert all(body["chat_template_kwargs"] == {"enable_thinking": True} for body in replay_bodies)
    # Series C twice, then R twice; six growing histories each.
    for series_index, replayed in enumerate((False, False, True, True)):
        for turn in range(6):
            body = replay_bodies[series_index * 6 + turn]
            assert len(body["messages"]) == 2 * turn + 1
            assert body["messages"][-1] == {"role": "user", "content": REPLAY_PROMPTS[turn]}
            assistants = [m for m in body["messages"] if m["role"] == "assistant"]
            assert all(("reasoning_content" in m) is replayed for m in assistants)


async def test_qwen36_switch_on_and_replay_no_effect_despite_r_below_c(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Rule 2 with the plain request reasoning ⇒ default on. Its resend
    series has R < C on three of turns 2–6 — a bare R < C would call replay
    harmful; the 1.5× margin does not."""
    fake.reasoning_policy = QWEN36
    result = await wizard(upstream_client, existing=model_row())
    assert statuses(result)["shape"] == "pass"
    expected = reasoning.preset_values("switch_enable_thinking")
    expected["reasoning_default"] = "on"
    assert result["proposed"] == {**expected, "vision": True}
    replay = steps(result)["replay"]["data"]
    assert replay["C"] == [507, 767, 865, 558, 578, 725]
    assert replay["R"] == [507, 601, 865, 558, 567, 676]
    assert sum(1 for t in range(1, 6) if replay["R"][t] < replay["C"][t]) == 3
    assert replay["verdict"] == "no effect"
    assert result["proposed"]["resend_reasoning"] is False
    assert "no effect" in steps(result)["replay"]["detail"]


async def test_qwen38_switch_with_gradient_recorded_and_replay_shrinks(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """The both-match case: off 0, low 85, high 107. A measured off wins —
    switch, with the effort gradient recorded in the report, not exposed as
    a shape. Its replay series shrink to about a third ⇒ harmful, off."""
    fake.reasoning_policy = QWEN38
    result = await wizard(upstream_client, existing=model_row())
    shape = steps(result)["shape"]["data"]
    assert shape["classification"]["shape"] == "switch"
    assert shape["classification"]["gradient"] == {"low": 85, "high": 107, "ordered": False}
    assert result["proposed"]["reasoning_shape"] == "switch"
    assert result["proposed"]["reasoning_default"] == "on"
    replay = steps(result)["replay"]["data"]
    assert replay["C"] == [151, 106, 265, 272, 292, 183]
    assert replay["R"] == [151, 99, 58, 52, 57, 52]
    assert replay["verdict"] == "shrinks"
    assert result["proposed"]["resend_reasoning"] is False
    assert "harmful" in steps(result)["replay"]["detail"]
    assert statuses(result)["replay"] == "pass"


async def test_replay_dial_is_a_dial_at_high_that_needs_replay_and_does_not_see(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Rule 3: low 111 < high 263 on both repeats (≥ 1.5×) ⇒ dial; the
    default is the level nearest the plain request's length (263 ⇒ high).
    Content-only history kills its reasoning from turn 2 while replayed
    traces keep it ⇒ resend on. Its image requests are ACCEPTED and
    answered with a guess ⇒ vision off: acceptance proves nothing."""
    fake.reasoning_policy = REPLAY_DIAL
    result = await wizard(upstream_client, existing=model_row())
    assert statuses(result) == {
        "reachability": "pass",
        "cap": "pass",
        "usage": "pass",
        "shape": "pass",
        "vision": "info",
        "replay": "pass",
        "context_length": "info",
    }
    assert outcomes(result) == dict.fromkeys(FORMS, "present")
    shape = steps(result)["shape"]["data"]
    assert shape["classification"]["rule"] == 3
    assert shape["classification"]["ordering"] == "ordered"
    assert shape["channel"] == "field"
    # The replay preset IS the proposal: dial, default high, replay on.
    assert result["proposed"] == {
        **reasoning.preset_values("dial_reasoning_effort_replay"),
        # MEASURED: the level nearest the plain request's warm length is
        # high for this fake — the preset itself seeds medium since M5.9.
        "reasoning_default": "high",
        "vision": False,
    }
    assert result["unmeasured"] == []
    replay = steps(result)["replay"]["data"]
    assert replay["C"] == [785, 0, 0, 0, 0, 0]
    assert replay["cold"]["C"] == [701, 0, 0, 0, 0, 0]
    assert replay["R"] == [785, 135, 101, 89, 61, 65]
    assert replay["verdict"] == "dies"
    assert replay["fragment"] == {"reasoning_effort": "high"}  # the proposed default
    assert "required" in steps(result)["replay"]["detail"]
    vision = steps(result)["vision"]
    assert "does not see" in vision["detail"]
    assert vision["data"]["fragment"] == {"reasoning_effort": "low"}  # the lowest level
    assert vision["data"]["images"]["red"]["seen"] is False
    assert vision["data"]["images"]["blue"]["warm"]["outcome"] == "present"
    assert len(fake.requests) == FULL_RUN_REQUESTS
    bodies = fake.completion_bodies()
    assert all(body["reasoning_effort"] == "low" for body in bodies[16:20])
    assert all(body["reasoning_effort"] == "high" for body in bodies[20:44])


async def test_gpt_oss_is_a_dial_at_medium_that_rejects_images(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Rule 3 with three ordered levels (39 / 72 / 275); the plain request's
    72 sits on medium. Replay changes nothing. An error status on the image
    request ⇒ vision off with the error in the report."""
    fake.reasoning_policy = GPT_OSS
    fake.accept_images = False
    fake.reject_images_status = 500
    result = await wizard(upstream_client, existing=model_row())
    assert statuses(result)["shape"] == "pass"
    assert statuses(result)["vision"] == "fail"
    assert result["proposed"] == {
        **reasoning.preset_values("dial_reasoning_effort"),  # default medium, no replay
        "vision": False,
    }
    assert result["unmeasured"] == []
    vision = steps(result)["vision"]
    assert vision["detail"].startswith("image content part rejected")
    assert "HTTP 500" in vision["detail"]
    assert vision["data"]["images"]["red"]["warm"]["outcome"] == "rejected"
    assert "blue" not in vision["data"]["images"]  # not sent after a rejection
    replay = steps(result)["replay"]["data"]
    assert replay["C"] == replay["R"] == [75, 99, 198, 276, 351, 351]
    assert replay["verdict"] == "no effect"
    assert steps(result)["replay"]["data"]["fragment"] == {"reasoning_effort": "medium"}
    # One rejected image request instead of four.
    assert len(fake.requests) == FULL_RUN_REQUESTS - 3


async def test_inline_think_channel_is_recorded(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.reasoning_policy = policy(dict(QWEN38.forms), channel="inline", series=QWEN38.series)
    result = await wizard(upstream_client)
    assert steps(result)["shape"]["data"]["channel"] == "inline"
    assert "inline" in steps(result)["shape"]["detail"]
    assert result["proposed"]["reasoning_shape"] == "switch"


# --- the other classification outcomes --------------------------------------------


async def test_unclassified_matrix_proposes_no_reasoning_fields(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Rule 5: every form accepted, the switch-off form reasons, one effort
    level does not — no rule matches. No reasoning proposal: a row-less
    model carries the Always-on values unmeasured, replay is skipped, vision
    still runs, under a plain request."""
    fake.reasoning_policy = policy(
        {"plain": 100, "off": 100, "on": 100, "low": 0, "medium": 100, "high": 100}
    )
    result = await wizard(upstream_client)
    assert statuses(result)["shape"] == "inconclusive"
    assert statuses(result)["replay"] == "skipped"
    assert statuses(result)["vision"] == "pass"
    shape = steps(result)["shape"]
    assert shape["data"]["classification"]["shape"] == "unclassified"
    assert shape["data"]["classification"]["rule"] == 5
    assert "unclassified" in shape["detail"]
    assert "low=absent" in shape["detail"]
    assert result["proposed"] == {**reasoning.preset_values("always_on"), "vision": True}
    assert result["unmeasured"] == ["reasoning", "resend_reasoning"]
    vision_bodies = fake.completion_bodies()[16:20]
    assert all(
        "chat_template_kwargs" not in body and "reasoning_effort" not in body
        for body in vision_bodies
    )
    assert len(fake.requests) == FULL_RUN_REQUESTS - 24

    # With an existing row, its reasoning fields ride into the proposal unchanged.
    fake.requests.clear()
    row = model_row("dial_reasoning_effort_replay", vision=1)
    result = await wizard(upstream_client, existing=row)
    assert result["proposed"] == {
        **reasoning.preset_values("dial_reasoning_effort_replay"),
        "vision": True,
    }
    assert result["unmeasured"] == ["reasoning", "resend_reasoning"]
    assert "carried" in steps(result)["shape"]["detail"]
    assert "carried" in steps(result)["replay"]["detail"]
    # Never the existing row's fragment on the wire: vision ran plain.
    assert all("reasoning_effort" not in body for body in fake.completion_bodies()[16:20])


async def test_strict_endpoint_rejecting_every_form_is_no_reasoning(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Rule 1: the plain request never reasons and no ACCEPTED form does; a
    strict endpoint's 4xx on every reasoning key is expected, not a fault —
    listed in the report, never proposed."""
    fake.reasoning_policy = policy(
        {
            "plain": 0,
            "off": Reject(400),
            "on": Reject(400),
            "low": Reject(400),
            "medium": Reject(400),
            "high": Reject(400),
        }
    )
    result = await wizard(upstream_client)
    assert statuses(result)["shape"] == "pass"
    assert statuses(result)["replay"] == "skipped"
    assert "no reasoning observed" in steps(result)["replay"]["detail"]
    shape = steps(result)["shape"]
    assert shape["data"]["classification"]["rule"] == 1
    assert shape["data"]["classification"]["rejected"] == ["off", "on", "low", "medium", "high"]
    assert "rejected or failed forms: off, on, low, medium, high" in shape["detail"]
    assert outcomes(result)["off"] == "rejected"
    assert shape["data"]["matrix"]["off"]["warm"]["status"] == 400
    assert result["proposed"] == {**reasoning.preset_values("no_reasoning"), "vision": True}
    assert result["unmeasured"] == []
    # A rejected form is final: no warm repeat is spent on it.
    assert len(fake.requests) == 1 + 2 + 2 + 2 + 5 + 4


async def test_rejected_switch_on_form_falls_back_to_an_effort_level(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Rule 2 when (c) is rejected: the ON fragment is the first unsaturated
    present effort level (medium here — low saturates), still a switch."""
    forms = dict(GEMMA.forms)
    forms["on"] = Reject(400)
    fake.reasoning_policy = policy(forms, series=GEMMA.series)
    result = await wizard(upstream_client)
    assert result["proposed"]["reasoning_shape"] == "switch"
    assert result["proposed"]["reasoning_fragments"] == {
        "off": SWITCH_OFF,
        "on": {"reasoning_effort": "medium"},
    }
    assert result["proposed"]["reasoning_default"] == "off"
    replay_bodies = fake.completion_bodies()[19:43]
    assert all(body["reasoning_effort"] == "medium" for body in replay_bodies)


async def test_plain_request_failing_is_inconclusive_and_carries_the_row(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Only the shape step's plain request fails (the cap step's plain
    counting prompt is fine): no reasoning fields are proposed, the row's
    ride into the proposal unchanged; step 5 (vision) runs plain and step 6
    (replay) is skipped, having no measured shape to replay under."""
    fake.reasoning_policy = policy(dict(REPLAY_DIAL.forms), channel="reasoning_content")
    fake.reject_when = lambda body: (
        500
        if body["messages"][-1]["content"] == SHAPE_PROMPT
        and "chat_template_kwargs" not in body
        and "reasoning_effort" not in body
        else None
    )
    row = model_row("dial_reasoning_effort_replay")
    result = await wizard(upstream_client, existing=row)
    shape = steps(result)["shape"]
    assert shape["status"] == "inconclusive"
    assert shape["data"]["classification"]["shape"] == "inconclusive"
    assert "plain request was rejected" in shape["detail"]
    assert result["proposed"] == {
        **reasoning.preset_values("dial_reasoning_effort_replay"),
        "vision": True,
    }
    assert result["unmeasured"] == ["reasoning", "resend_reasoning"]
    assert statuses(result)["replay"] == "skipped"
    assert steps(result)["vision"]["data"]["fragment"] == {}


async def test_saturated_ordering_pair_is_retried_at_double_the_cap(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Two-sided saturation: both ordering levels hit the cap ⇒ the pair is
    retried once at double the cap, where they finish and order ⇒ dial."""
    fake.reasoning_policy = policy(
        {
            "plain": 700,
            "off": 700,
            "on": 700,
            "low": 4500,  # 1125 tokens: saturates at 1024, finishes at 2048
            "medium": 300,
            "high": 8000,  # 2000 tokens: same
        },
        channel="reasoning_content",
    )
    result = await wizard(upstream_client)
    assert outcomes(result)["low"] == "saturated" and outcomes(result)["high"] == "saturated"
    shape = steps(result)["shape"]
    assert shape["status"] == "pass"
    assert shape["data"]["retry"]["low"]["outcome"] == "present"
    assert shape["data"]["retry"]["low"]["cap"] == 2 * WIZARD_OUTPUT_CAP
    assert shape["data"]["retry"]["high"]["warm"]["chars"] == 8000
    assert shape["data"]["classification"]["ordering"] == "ordered"
    assert result["proposed"]["reasoning_shape"] == "dial"
    assert result["proposed"]["reasoning_levels"] == ["low", "medium", "high"]
    assert result["proposed"]["reasoning_default"] == "medium"  # nearest the plain 700
    assert result["unmeasured"] == []
    retry_bodies = fake.completion_bodies()[16:20]
    assert [body["max_tokens"] for body in retry_bodies] == [2 * WIZARD_OUTPUT_CAP] * 4
    assert [body["reasoning_effort"] for body in retry_bodies] == ["low", "low", "high", "high"]
    assert len(fake.requests) == FULL_RUN_REQUESTS + 4


async def test_saturation_surviving_the_retry_proposes_an_unconfirmed_dial(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """One-sided after the retry: high still saturates at double the cap ⇒
    the ordering is inconclusive, and the wizard still proposes dial with
    the highest non-saturated level as default rather than writing a dial
    model as always-on."""
    fake.reasoning_policy = policy(
        {"plain": 700, "off": 700, "on": 700, "low": 4500, "medium": 300, "high": 20000},
        channel="reasoning_content",
    )
    result = await wizard(upstream_client)
    shape = steps(result)["shape"]
    assert shape["status"] == "pass"
    assert shape["data"]["retry"]["high"]["outcome"] == "saturated"
    assert shape["data"]["classification"]["ordering"] == "inconclusive"
    assert "unconfirmed" in shape["detail"]
    assert result["proposed"]["reasoning_shape"] == "dial"
    assert result["proposed"]["reasoning_default"] == "medium"
    assert statuses(result)["replay"] == "pass"  # runs under the proposed default


async def test_every_form_present_without_ordering_is_always_on(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Rule 4: no off exists (every form reasons) and the effort levels do
    not order ⇒ none with the Always-on preset; replay runs under {}."""
    fake.reasoning_policy = policy(
        {"plain": 700, "off": 650, "on": 720, "low": 700, "medium": 690, "high": 710}
    )
    result = await wizard(upstream_client)
    shape = steps(result)["shape"]
    assert shape["data"]["classification"] == {
        "rule": 4,
        "shape": "none",
        "preset": "always_on",
        "ordering": "unordered",
        "gradient": {"low": 700, "high": 710, "ordered": False},
        "rejected": [],
    }
    assert result["proposed"] == {**reasoning.preset_values("always_on"), "vision": True}
    assert steps(result)["replay"]["data"]["fragment"] == {}
    assert all(
        "reasoning_effort" not in body and "chat_template_kwargs" not in body
        for body in fake.completion_bodies()[16:44]
    )


def test_classify_matrix_rules_directly() -> None:
    """The pure classifier on hand-built matrices: the branches the scripted
    models do not reach."""
    # Rule 2 with only the plain request reasoning: ON is the plain form.
    result = classify_matrix(
        matrix(plain=sample("present", 300), off=sample("absent"), on=sample("rejected"))
    )
    assert result["rule"] == 2
    assert result["struct"]["reasoning_fragments"] == {"off": SWITCH_OFF, "on": {}}
    assert result["struct"]["reasoning_default"] == "on"
    # Rule 2 needs the OFF form absent on BOTH repeats.
    result = classify_matrix(
        matrix(plain=sample("present", 300), off=(sample("present", 5), sample("absent")))
    )
    assert result["rule"] == 5
    # Rule 2 precedes rule 3: a measured off wins even when low/high clear
    # the dial margin (qwen3.8's 85/107 does not); the gradient is recorded,
    # not exposed as a shape.
    result = classify_matrix(
        matrix(
            plain=sample("present", 300),
            off=sample("absent"),
            on=sample("present", 300),
            low=sample("present", 100),
            medium=sample("present", 200),
            high=sample("present", 300),
        )
    )
    assert result["rule"] == 2 and result["shape"] == "switch"
    assert result["gradient"] == {"low": 100, "high": 300, "ordered": True}
    assert "a gradient recorded, not exposed" in result["detail"]
    # Rule 3 skips a rejected middle level: the accepted levels in order.
    result = classify_matrix(
        matrix(
            plain=sample("present", 250),
            off=sample("present", 250),
            on=sample("present", 250),
            low=sample("present", 100),
            medium=sample("rejected"),
            high=sample("present", 250),
        )
    )
    assert result["rule"] == 3 and result["ordering"] == "ordered"
    assert result["struct"]["reasoning_levels"] == ["low", "high"]
    assert result["struct"]["reasoning_default"] == "high"
    assert result["rejected"] == ["medium"]
    # Rule 3 needs low < high on BOTH repeats, not just warm.
    result = classify_matrix(
        matrix(
            plain=sample("present", 250),
            off=sample("present", 250),
            on=sample("present", 250),
            low=(sample("present", 300), sample("present", 100)),
            medium=sample("present", 150),
            high=sample("present", 250),
        )
    )
    assert result["rule"] == 4
    # Without an ordering pair (high rejected) every-present is Always on.
    result = classify_matrix(
        matrix(
            plain=sample("present", 250),
            off=sample("present", 250),
            on=sample("present", 250),
            low=sample("present", 100),
            medium=sample("present", 150),
            high=sample("rejected"),
        )
    )
    assert result["rule"] == 4
    # A saturated ordering level asks for the retry; the retry decides.
    saturated = matrix(
        plain=sample("present", 250),
        off=sample("present", 250),
        on=sample("present", 250),
        low=sample("present", 100),
        medium=sample("present", 150),
        high=sample("saturated", 4096),
    )
    assert classify_matrix(saturated)["needs_retry"] is True
    retried = classify_matrix(
        saturated,
        {"low": (sample("present", 100),) * 2, "high": (sample("present", 900),) * 2},
    )
    assert retried["rule"] == 3 and retried["ordering"] == "ordered"
    # Defaults compare warm lengths — the retry's for the retried pair: medium
    # (150) is nearer the plain 250 than low (100) or the retried high (900).
    assert retried["struct"]["reasoning_default"] == "medium"
    # Inconclusive: the plain request timed out on the warm repeat.
    result = classify_matrix(matrix(plain=(sample("present", 250), sample("timed out"))))
    assert result["shape"] == "inconclusive" and result["struct"] is None


def test_replay_verdict_pinned_to_the_measured_series() -> None:
    no_sat = [False] * 6
    replay_c, replay_r = [785, 0, 0, 0, 0, 0], [785, 135, 101, 89, 61, 65]
    assert replay_verdict(replay_c, replay_r, no_sat, no_sat) == "dies"
    assert (
        replay_verdict([151, 106, 265, 272, 292, 183], [151, 99, 58, 52, 57, 52], no_sat, no_sat)
        == "shrinks"
    )
    qwen36_c, qwen36_r = [507, 767, 865, 558, 578, 725], [507, 601, 865, 558, 567, 676]
    assert sum(1 for t in range(1, 6) if qwen36_r[t] < qwen36_c[t]) == 3
    assert replay_verdict(qwen36_c, qwen36_r, no_sat, no_sat) == "no effect"
    assert (
        replay_verdict(
            [201, 312, 298, 294, 355, 376], [306, 283, 355, 370, 396, 341], no_sat, no_sat
        )
        == "no effect"
    )
    gpt = [75, 99, 198, 276, 351, 351]
    assert replay_verdict(gpt, gpt, no_sat, no_sat) == "no effect"
    # Turn 1 zero in either series: not measurable.
    assert replay_verdict([0, 0, 0, 0, 0, 0], [785, 135, 101, 89, 61, 65], no_sat, no_sat) == (
        "not measurable"
    )
    assert replay_verdict([785, 0, 0, 0, 0, 0], [0, 135, 101, 89, 61, 65], no_sat, no_sat) == (
        "not measurable"
    )
    # Dies needs at least three turns.
    assert (
        replay_verdict([785, 0, 0, 120, 120, 120], [785, 100, 100, 100, 100, 100], no_sat, no_sat)
        == "no effect"
    )
    # Shrinks counts only unsaturated turns, and never a zero C.
    c_sat = [False, True, True, True, False, False]
    assert (
        replay_verdict([151, 106, 265, 272, 292, 183], [151, 99, 58, 52, 57, 52], c_sat, no_sat)
        == "no effect"
    )
    assert replay_verdict([5, 0, 0, 0, 0, 0], [5, 0, 0, 0, 0, 0], no_sat, no_sat) == "no effect"


async def test_turn_one_zero_makes_replay_unmeasurable(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """The proposal carries resend_reasoning false with the field listed as
    unmeasured — the badge then reads partial."""
    fake.reasoning_policy = policy(
        dict(REPLAY_DIAL.forms),
        channel="reasoning_content",
        series={"content_only": [0, 0, 0, 0, 0, 0], "resend": [785, 135, 101, 89, 61, 65]},
    )
    result = await wizard(upstream_client)
    assert statuses(result)["replay"] == "inconclusive"
    assert "not measurable" in steps(result)["replay"]["detail"]
    assert steps(result)["replay"]["data"]["verdict"] == "not measurable"
    assert result["proposed"]["resend_reasoning"] is False
    assert result["proposed"]["reasoning_shape"] == "dial"
    assert result["unmeasured"] == ["resend_reasoning"]


# --- the cap, usage and reachability steps ------------------------------------------


async def test_only_the_other_cap_name_honoured_selects_it_and_flags_the_endpoint(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.reasoning_policy = GEMMA
    fake.honoured_cap_params = {"max_completion_tokens"}
    result = await wizard(upstream_client)
    cap = steps(result)["cap"]
    assert cap["status"] == "pass"
    assert cap["data"]["honoured"] == "max_completion_tokens"
    assert cap["data"]["results"]["max_tokens"]["verdict"] == "ignored"
    assert cap["data"]["results"]["max_tokens"]["finish_reason"] == "stop"
    assert cap["data"]["results"]["max_completion_tokens"]["verdict"] == "honoured"
    assert "max_tokens ignored" in cap["detail"]
    assert result["report"]["endpoint_flags"] == [
        {
            "field": "output_cap_param",
            "configured": "max_tokens",
            "measured": "max_completion_tokens",
            "detail": result["report"]["endpoint_flags"][0]["detail"],
        }
    ]
    assert "endpoint form" in result["report"]["endpoint_flags"][0]["detail"]
    # Every later request carries the cap under the honoured name only.
    later = fake.completion_bodies()[2:]
    assert later and all(
        body["max_completion_tokens"] == WIZARD_OUTPUT_CAP and "max_tokens" not in body
        for body in later
    )
    assert result["proposed"] is not None


async def test_rejected_cap_name_selects_the_other(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.reasoning_policy = GEMMA
    fake.reject_when = lambda body: 400 if "max_tokens" in body else None
    result = await wizard(upstream_client, endpoint=endpoint_row(output_cap_param="max_tokens"))
    cap = steps(result)["cap"]
    assert cap["status"] == "pass"
    assert cap["data"]["results"]["max_tokens"]["verdict"] == "rejected"
    assert cap["data"]["results"]["max_tokens"]["status"] == 400
    assert cap["data"]["honoured"] == "max_completion_tokens"
    assert [flag["field"] for flag in result["report"]["endpoint_flags"]] == ["output_cap_param"]
    assert result["proposed"] is not None


async def test_no_cap_name_honoured_stops_after_step_two(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.reasoning_policy = GEMMA
    fake.reject_when = lambda body: (
        400 if "max_tokens" in body or "max_completion_tokens" in body else None
    )
    result = await wizard(upstream_client, existing=model_row())
    assert statuses(result) == {
        "reachability": "pass",
        "cap": "fail",
        "usage": "skipped",
        "shape": "skipped",
        "vision": "skipped",
        "replay": "skipped",
        "context_length": "info",
    }
    assert "stops here" in steps(result)["cap"]["detail"]
    assert "stopped at step 'cap'" in steps(result)["shape"]["detail"]
    assert result["proposed"] is None
    assert result["unmeasured"] == []
    assert len(fake.requests) == 3

    # Accepted but ignored on both names is the same stop: nothing proved.
    fake.reject_when = None
    fake.honoured_cap_params = set()
    fake.requests.clear()
    result = await wizard(upstream_client)
    assert statuses(result)["cap"] == "fail"
    assert "max_tokens ignored" in steps(result)["cap"]["detail"]
    assert result["proposed"] is None


async def test_configured_cap_name_the_wizard_never_probes_still_reports(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """``output_cap_param`` is free text on the endpoint row, so it need not
    be one of the two names step 2 probes: the flag still fires, the honoured
    name is still chosen, and the run still completes."""
    fake.reasoning_policy = GEMMA
    result = await wizard(upstream_client, endpoint=endpoint_row(output_cap_param="max_new_tokens"))
    assert statuses(result)["cap"] == "pass"
    assert steps(result)["cap"]["data"]["honoured"] == "max_tokens"
    flag = result["report"]["endpoint_flags"][0]
    assert flag["field"] == "output_cap_param"
    assert flag["configured"] == "max_new_tokens"
    assert flag["measured"] == "max_tokens"
    assert "not a name the wizard probes" in flag["detail"]
    assert result["proposed"] is not None
    # Every later request carries the cap under the MEASURED name.
    later = fake.completion_bodies()[2:]
    assert later and all(body["max_tokens"] == WIZARD_OUTPUT_CAP for body in later)


async def test_a_length_finish_at_the_engines_own_ceiling_is_not_honoured(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """A ``length`` finish proves the cap name only when the token count
    agrees: an engine that truncates at its own ceiling (and volunteers usage
    unasked) would otherwise be recorded as honouring a name it drops, and
    every later step would send its cap under a parameter that does nothing."""
    fake.reasoning_policy = GEMMA
    fake.honoured_cap_params = {"max_completion_tokens"}
    fake.server_ceiling_chars = 200  # 50 completion tokens, not the 10 asked for
    fake.stream_usage_unsolicited = True
    result = await wizard(upstream_client)
    results = steps(result)["cap"]["data"]["results"]
    assert results["max_tokens"]["verdict"] == "ignored"
    assert results["max_tokens"]["finish_reason"] == "length"
    assert "50 completion tokens" in results["max_tokens"]["detail"]
    assert results["max_completion_tokens"]["verdict"] == "honoured"
    assert results["max_completion_tokens"]["usage"]["completion_tokens"] == CAP_PROBE_TOKENS
    assert steps(result)["cap"]["data"]["honoured"] == "max_completion_tokens"
    assert "cut at 50 completion tokens" in steps(result)["cap"]["detail"]


async def test_both_cap_names_demoted_by_the_token_count_stops_the_run(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.reasoning_policy = GEMMA
    fake.honoured_cap_params = set()
    fake.server_ceiling_chars = 200
    fake.stream_usage_unsolicited = True
    result = await wizard(upstream_client)
    assert statuses(result)["cap"] == "fail"
    assert steps(result)["cap"]["data"]["honoured"] is None
    later_steps = ("usage", "shape", "vision", "replay")
    assert all(statuses(result)[step] == "skipped" for step in later_steps)
    assert result["proposed"] is None


async def test_usage_without_a_token_count_leaves_the_verdict_alone(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """The cross-check is a corroboration, not a requirement: an endpoint that
    sends usage without an integer completion_tokens is judged on the finish
    reason alone, as one that sends no usage at all is."""
    fake.reasoning_policy = GEMMA
    fake.stream_usage_unsolicited = True
    fake.usage_extra = {"completion_tokens": "many"}
    result = await wizard(upstream_client)
    assert steps(result)["cap"]["data"]["results"]["max_tokens"]["verdict"] == "honoured"
    assert steps(result)["cap"]["data"]["honoured"] == "max_tokens"


async def test_usage_arrival_is_reported_and_flagged_against_the_endpoint(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.reasoning_policy = GEMMA
    fake.stream_usage = False
    result = await wizard(upstream_client)
    usage = steps(result)["usage"]
    assert usage["status"] == "info"
    assert "did not arrive" in usage["detail"]
    assert usage["data"]["usage_arrived"] is False
    assert fake.completion_bodies()[2]["stream_options"] == {"include_usage": True}
    assert result["report"]["endpoint_flags"] == [
        {
            "field": "send_include_usage",
            "configured": True,
            "measured": False,
            "detail": result["report"]["endpoint_flags"][0]["detail"],
        }
    ]

    # The other disagreement: usage arrives, but the endpoint has the switch off.
    fake.stream_usage = True
    result = await wizard(upstream_client, endpoint=endpoint_row(send_include_usage=0))
    usage = steps(result)["usage"]
    assert usage["status"] == "pass"
    assert usage["data"]["usage_arrived"] is True
    assert usage["warm" if "warm" in usage else "data"]["warm"]["usage"]["completion_tokens"] >= 1
    flags = result["report"]["endpoint_flags"]
    assert [(f["field"], f["configured"], f["measured"]) for f in flags] == [
        ("send_include_usage", False, True)
    ]

    # Agreement either way: no flag.
    result = await wizard(upstream_client)
    assert result["report"]["endpoint_flags"] == []


async def test_down_endpoint_fails_reachability_and_skips_everything(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.reasoning_policy = GEMMA
    fake.down = True
    result = await wizard(upstream_client, existing=model_row(vision=1))
    assert statuses(result) == {
        "reachability": "fail",
        "cap": "skipped",
        "usage": "skipped",
        "shape": "skipped",
        "vision": "skipped",
        "replay": "skipped",
        "context_length": "info",
    }
    assert "unreachable" in steps(result)["reachability"]["detail"]
    assert "stopped at step 'reachability'" in steps(result)["cap"]["detail"]
    assert result["proposed"] is None
    assert result["unmeasured"] == []
    assert len(fake.requests) == 1  # the listing only


async def test_unlisted_model_and_listing_error_stop_the_run(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.reasoning_policy = GEMMA
    result = await wizard(upstream_client, model="unlisted")
    assert statuses(result)["reachability"] == "fail"
    assert "does not list this model" in steps(result)["reachability"]["detail"]
    assert statuses(result)["cap"] == "skipped"
    assert result["proposed"] is None

    class NoListing(FakeOpenAI):
        def _handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/v1/models"):
                self.requests.append(request)
                return httpx.Response(404, json={"error": {"message": "no models route"}})
            return super()._handle(request)

    no_listing = NoListing()
    async with make_client(make_settings(Path("/tmp/unused")), transport=no_listing.transport) as c:
        result = await wizard(c)
    assert statuses(result)["reachability"] == "fail"
    assert "HTTP 404" in steps(result)["reachability"]["detail"]
    assert len(no_listing.requests) == 1


def _stopped_at_reachability(result: dict[str, Any], status: str) -> None:
    assert statuses(result) == {
        "reachability": status,
        "cap": "skipped",
        "usage": "skipped",
        "shape": "skipped",
        "vision": "skipped",
        "replay": "skipped",
        "context_length": "info",
    }
    assert "stopped at step 'reachability'" in steps(result)["cap"]["detail"]
    assert result["proposed"] is None
    assert result["unmeasured"] == []


async def test_slow_listing_is_inconclusive_not_a_dead_model(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M4: a listing that outruns the probe timeout on a host that answered
    says nothing about the model — ``inconclusive``, and the run still stops
    (nothing to measure)."""
    fake.reasoning_policy = GEMMA
    monkeypatch.setattr(upstream, "PROBE_TIMEOUT_S", 0.05)
    fake.models_delay_s = 0.5
    started = asyncio.get_running_loop().time()
    result = await wizard(upstream_client, existing=model_row())
    assert asyncio.get_running_loop().time() - started < 0.4
    _stopped_at_reachability(result, "inconclusive")
    detail = steps(result)["reachability"]["detail"]
    assert "inconclusive" in detail and "0.05 s" in detail and "nothing to measure" in detail
    assert len(fake.requests) == 1  # the listing only


async def test_listing_outrunning_the_wizard_bound_is_inconclusive(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.reasoning_policy = GEMMA
    fake.models_delay_s = 5.0  # within the probe timeout, beyond this run's bound
    started = asyncio.get_running_loop().time()
    result = await wizard(upstream_client, request_timeout_s=0.05)
    assert asyncio.get_running_loop().time() - started < 1.0
    _stopped_at_reachability(result, "inconclusive")
    assert "0.05 s" in steps(result)["reachability"]["detail"]


@pytest.mark.parametrize(
    ("status", "expected"),
    [(504, "inconclusive"), (502, "inconclusive"), (503, "fail"), (401, "fail"), (500, "fail")],
)
async def test_listing_status_splits_inconclusive_from_fail(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient, status: int, expected: str
) -> None:
    """The router's split: 504 (connected, no answer in time) and 502
    (failed after connecting) are inconclusive; 503 (never connected) and
    every 4xx/5xx besides are definitive failures — the same table the
    availability route uses."""
    fake.reasoning_policy = GEMMA
    fake.models_status = status
    fake.models_body = {"error": {"code": "scripted", "message": "the model is busy"}}
    result = await wizard(upstream_client, existing=model_row())
    _stopped_at_reachability(result, expected)
    detail = steps(result)["reachability"]["detail"]
    assert f"HTTP {status}" in detail
    assert ("inconclusive" in detail) is (expected == "inconclusive")
    assert len(fake.requests) == 1


async def test_connect_timeout_is_a_definitive_failure(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.down = True
    fake.down_exc = httpx.ConnectTimeout
    result = await wizard(upstream_client)
    _stopped_at_reachability(result, "fail")
    assert "unreachable" in steps(result)["reachability"]["detail"]


# --- bounds: the per-request timeout and the never-raise guarantee --------------------


async def test_hung_requests_time_out_individually_and_stop_the_run(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.reasoning_policy = GEMMA
    fake.delay_s = 5.0
    started = asyncio.get_running_loop().time()
    result = await wizard(upstream_client, request_timeout_s=0.05)
    elapsed = asyncio.get_running_loop().time() - started
    assert statuses(result)["reachability"] == "pass"  # /v1/models is not delayed
    cap = steps(result)["cap"]
    assert cap["status"] == "fail"
    for name in ("max_tokens", "max_completion_tokens"):
        assert cap["data"]["results"][name]["verdict"] == "timed out"
        assert cap["data"]["results"][name]["detail"] == "timed out after 0.05 s"
    assert statuses(result)["shape"] == "skipped"
    assert result["proposed"] is None
    assert elapsed < 2.0  # two bounded waits, not two 5 s ones


async def test_transport_errors_and_garbage_become_report_entries() -> None:
    class Erratic(FakeOpenAI):
        mode = "raise"

        def _handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/v1/models"):
                return super()._handle(request)
            self.requests.append(request)
            if self.mode == "raise":
                raise RuntimeError("boom")
            if self.mode == "gone":
                raise httpx.ConnectError("gone", request=request)
            return httpx.Response(200, text="<html>not json</html>")

    fake = Erratic(models=["test-model"])
    async with make_client(make_settings(Path("/tmp/unused")), transport=fake.transport) as c:
        result = await wizard(c)
        cap = steps(result)["cap"]["data"]["results"]
        assert cap["max_tokens"]["verdict"] == "error"
        assert cap["max_tokens"]["detail"] == "unexpected error: RuntimeError"
        assert "boom" not in json.dumps(result)
        assert result["proposed"] is None

        fake.mode = "gone"
        result = await wizard(c)
        assert steps(result)["cap"]["data"]["results"]["max_tokens"]["verdict"] == "error"
        assert steps(result)["cap"]["data"]["results"]["max_tokens"]["detail"].startswith(
            "unreachable:"
        )

        fake.mode = "garbage"
        result = await wizard(c)
        assert steps(result)["cap"]["data"]["results"]["max_tokens"]["verdict"] == "rejected"
        assert "did not stream" in steps(result)["cap"]["data"]["results"]["max_tokens"]["detail"]


async def test_report_carries_no_model_output_and_no_api_key(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """Lengths, statuses and scrubbed lines only: no reasoning text, no
    content, no image bytes — and the key an upstream echoes stays out."""
    fake.reasoning_policy = GEMMA
    result = await wizard(upstream_client, existing=model_row())
    serialized = json.dumps(result)
    assert "thinkthink" not in serialized  # the fake's filler trace
    assert COUNTING not in serialized
    assert "Red." not in serialized and "Blue." not in serialized
    assert image_data_url((220, 20, 20)).split(",", 1)[1] not in serialized

    key = "sk-live-SECRETKEY1234"

    class EchoesAuth(FakeOpenAI):
        def _handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/v1/chat/completions"):
                self.requests.append(request)
                auth = request.headers.get("Authorization", "")
                return httpx.Response(401, json={"error": f"invalid api key: {auth}"})
            return super()._handle(request)

    echoing = EchoesAuth(models=["test-model"])
    async with make_client(make_settings(Path("/tmp/unused")), transport=echoing.transport) as c:
        result = await wizard(c, endpoint=endpoint_row(api_key=key))
    assert echoing.requests[1].headers["Authorization"] == f"Bearer {key}"  # it WAS sent
    cap = steps(result)["cap"]["data"]["results"]["max_tokens"]
    assert cap["verdict"] == "rejected" and "HTTP 401" in cap["detail"]
    assert key not in json.dumps(result)
    assert "Bearer" not in json.dumps(result)


async def test_a_fat_usage_object_is_not_echoed_into_the_report(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """The endpoint's ``usage`` object is untrusted JSON of any size, and the
    report is stored per model and re-served on every admin page load: only
    the integer token counts survive it."""
    fake.reasoning_policy = GEMMA
    fake.stream_usage_unsolicited = True
    fake.usage_extra = {"junk": "A" * 100_000, "nested": {"more": ["B" * 10_000]}}
    result = await wizard(upstream_client, existing=model_row())
    serialized = json.dumps(result)
    assert "AAAA" not in serialized and "BBBB" not in serialized
    assert len(serialized) < 20_000  # ~20 samples, each carrying three integers
    reported = [
        entry["usage"]
        for step in result["report"]["steps"]
        for entry in _samples(step["data"])
        if entry.get("usage") is not None
    ]
    assert reported
    assert all(
        set(usage) <= {"prompt_tokens", "completion_tokens", "total_tokens"}
        and all(isinstance(value, int) for value in usage.values())
        for usage in reported
    )


async def test_an_unbounded_finish_reason_is_bounded_everywhere_it_lands(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    """``finish_reason`` is the endpoint's string too, and the cap step's
    summary interpolates it."""
    fake.reasoning_policy = GEMMA
    fake.finish_reason_override = "stopped because " + "Z" * 100_000
    result = await wizard(upstream_client)
    serialized = json.dumps(result)
    assert "Z" * (DETAIL_EXCERPT_CHARS + 1) not in serialized
    assert len(serialized) < 20_000
    reasons = [
        entry["finish_reason"]
        for step in result["report"]["steps"]
        for entry in _samples(step["data"])
        if entry.get("finish_reason")
    ]
    assert reasons and all(len(reason) <= DETAIL_EXCERPT_CHARS for reason in reasons)


async def test_a_bug_inside_a_step_lands_in_the_report_not_as_an_exception(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The module's promise: every failure, a bug in a step included, becomes
    a report — so the route answers 200 and the run is still stored."""
    fake.reasoning_policy = GEMMA

    async def boom(self: Any) -> None:
        raise RuntimeError("scripted step bug")

    monkeypatch.setattr(wizard_module._Run, "_usage", boom)
    result = await wizard(upstream_client, existing=model_row())
    assert statuses(result) == {
        "reachability": "pass",
        "cap": "pass",
        "usage": "inconclusive",
        "shape": "skipped",
        "vision": "skipped",
        "replay": "skipped",
        "context_length": "info",
    }
    assert "RuntimeError" in steps(result)["usage"]["detail"]
    assert "stopped at step 'usage'" in steps(result)["shape"]["detail"]
    assert "scripted step bug" not in json.dumps(result)
    assert result["proposed"] is None


async def test_a_bug_in_the_context_length_step_keeps_the_rest_of_the_report(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    # An unreadable row (hand-edited context_length) must not lose the run.
    fake.reasoning_policy = GEMMA
    result = await wizard(upstream_client, existing=model_row(context_length="not a number"))
    assert statuses(result)["context_length"] == "inconclusive"
    assert "ValueError" in steps(result)["context_length"]["detail"]
    assert statuses(result)["shape"] == "pass"
    assert result["proposed"] is not None


# --- the route -------------------------------------------------------------------


def wizard_url(model: str = "test-model", endpoint_id: str = "ep-1") -> str:
    return f"/api/admin/endpoints/{endpoint_id}/models/{model}/wizard"


async def stored_run(app: FastAPI, model: str = "test-model") -> dict[str, Any] | None:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute("SELECT * FROM wizard_runs WHERE model = ?", (model,))
        row = await cursor.fetchone()
        return dict(row) if row is not None else None
    finally:
        await db.close()


async def settings_of(client: httpx.AsyncClient, model: str = "test-model") -> dict[str, Any]:
    response = await client.get("/api/admin/endpoints/ep-1", headers=as_admin())
    assert response.status_code == 200, response.text
    entry = next(m for m in response.json()["models"] if m["model"] == model)
    return entry["settings"]


async def put_row(
    client: httpx.AsyncClient, proposed: dict[str, Any], model: str = "test-model", **fields: Any
) -> dict[str, Any]:
    body = {"context_length": 8192, "enabled": True, **proposed, **fields}
    response = await client.put(
        f"/api/admin/endpoints/ep-1/models/{model}", json=body, headers=as_admin()
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_route_returns_the_result_persists_it_and_the_badge_follows(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    fake_openai.reasoning_policy = GEMMA
    await seed_model(app)  # always_on, vision off
    response = await client.post(wizard_url(), headers=as_admin() | JSON)
    assert response.status_code == 200, response.text
    result = response.json()
    assert set(result) == {"ran_at", "report", "proposed", "unmeasured"}
    assert [s["id"] for s in result["report"]["steps"]] == list(STEP_IDS)
    switch = reasoning.preset_values("switch_enable_thinking")
    assert result["proposed"] == {**switch, "vision": True}
    assert result["unmeasured"] == []

    run = await stored_run(app)
    assert run is not None
    assert run["ran_at"] == result["ran_at"]
    assert json.loads(run["report"]) == result["report"]
    assert json.loads(run["proposed"]) == result["proposed"]
    assert json.loads(run["unmeasured"]) == []

    # The row is untouched and disagrees with the proposal: unverified, with the run's time.
    settings = await settings_of(client)
    assert settings["reasoning_shape"] == "none" and settings["vision"] is False
    assert settings["verified"] == {
        "status": "unverified",
        "unmeasured": [],
        "ran_at": result["ran_at"],
    }

    # Writing the proposal verifies the row at once; an edit to a measured field un-badges it.
    saved = await put_row(client, result["proposed"])
    assert saved["verified"]["status"] == "verified"
    assert saved["reasoning_shape"] == "switch" and saved["vision"] is True
    assert (await settings_of(client))["verified"]["status"] == "verified"
    saved = await put_row(client, {**result["proposed"], "vision": False})
    assert saved["verified"]["status"] == "unverified"
    # The default is a preference — overriding it keeps the badge.
    saved = await put_row(client, {**result["proposed"], "reasoning_default": "on"})
    assert saved["verified"]["status"] == "verified"
    saved = await put_row(client, result["proposed"], context_length=32768, display_name="G")
    assert saved["verified"]["status"] == "verified"  # unmeasured fields are outside the badge

    # A preset saved over the row that disagrees drops the badge by itself.
    saved = await put_row(client, {**reasoning.preset_values("always_on"), "vision": True})
    assert saved["verified"]["status"] == "unverified"
    assert (await settings_of(client))["verified"]["status"] == "unverified"


async def test_route_runs_for_a_row_less_model_and_the_run_outlives_the_row(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    fake_openai.models = ["test-model", "fresh"]
    fake_openai.reasoning_policy = REPLAY_DIAL
    await seed_model(app)  # only to create the endpoint row
    response = await client.post(wizard_url(model="fresh"), headers=as_admin() | JSON)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["proposed"] == {
        **reasoning.preset_values("dial_reasoning_effort_replay"),
        "reasoning_default": "high",  # measured, as above
        "vision": False,
    }
    context = next(s for s in result["report"]["steps"] if s["id"] == "context_length")
    assert context["status"] == "info" and "not yet asserted" in context["detail"]
    assert context["data"]["context_length"] is None
    assert (await stored_run(app, "fresh")) is not None

    # The row created from the proposal is verified at once.
    saved = await put_row(client, result["proposed"], model="fresh")
    assert saved["verified"]["status"] == "verified"
    # Deleting the row leaves the run; re-creating a matching row is verified again.
    response = await client.delete(
        "/api/admin/endpoints/ep-1/models/fresh", headers=as_admin() | JSON
    )
    assert response.status_code == 204
    assert (await stored_run(app, "fresh")) is not None
    saved = await put_row(client, result["proposed"], model="fresh")
    assert saved["verified"]["status"] == "verified"


async def test_report_only_run_keeps_the_previous_proposal(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    fake_openai.reasoning_policy = GEMMA
    await seed_model(app)
    first = (await client.post(wizard_url(), headers=as_admin() | JSON)).json()
    await put_row(client, first["proposed"])
    assert (await settings_of(client))["verified"]["status"] == "verified"

    fake_openai.down = True
    response = await client.post(wizard_url(), headers=as_admin() | JSON)
    assert response.status_code == 200
    second = response.json()
    assert second["proposed"] is None
    assert second["report"]["steps"][0]["status"] == "fail"
    assert second["report"]["steps"][1]["status"] == "skipped"

    run = await stored_run(app)
    assert run is not None
    assert run["ran_at"] == second["ran_at"] != first["ran_at"] or run["ran_at"] == second["ran_at"]
    assert json.loads(run["report"]) == second["report"]  # the new report
    assert json.loads(run["proposed"]) == first["proposed"]  # the old proposal
    badge = (await settings_of(client))["verified"]
    assert badge["status"] == "verified" and badge["ran_at"] == second["ran_at"]


async def test_inconclusive_reachability_stores_report_only_and_keeps_the_proposal(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """M4: a router 504 on the listing is an inconclusive step 1 — the run
    stops, the report is stored, the previous proposal (and the badge it
    backs) survives."""
    fake_openai.reasoning_policy = GEMMA
    await seed_model(app)
    first = (await client.post(wizard_url(), headers=as_admin() | JSON)).json()
    await put_row(client, first["proposed"])
    assert (await settings_of(client))["verified"]["status"] == "verified"

    fake_openai.models_status = 504
    response = await client.post(wizard_url(), headers=as_admin() | JSON)
    assert response.status_code == 200
    second = response.json()
    assert second["proposed"] is None
    assert second["report"]["steps"][0]["status"] == "inconclusive"
    assert "HTTP 504" in second["report"]["steps"][0]["detail"]
    assert second["report"]["steps"][1]["status"] == "skipped"

    run = await stored_run(app)
    assert run is not None
    assert run["ran_at"] == second["ran_at"]
    assert json.loads(run["report"]) == second["report"]  # the new report
    assert json.loads(run["proposed"]) == first["proposed"]  # the old proposal
    badge = (await settings_of(client))["verified"]
    assert badge["status"] == "verified" and badge["ran_at"] == second["ran_at"]


async def test_partial_badge_lists_what_the_run_could_not_measure(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    fake_openai.reasoning_policy = policy(
        dict(REPLAY_DIAL.forms),
        channel="reasoning_content",
        series={"content_only": [0, 0, 0, 0, 0, 0], "resend": [785, 135, 101, 89, 61, 65]},
        sees_images=False,
    )
    await seed_model(app)
    result = (await client.post(wizard_url(), headers=as_admin() | JSON)).json()
    assert result["unmeasured"] == ["resend_reasoning"]
    run = await stored_run(app)
    assert run is not None and json.loads(run["unmeasured"]) == ["resend_reasoning"]
    saved = await put_row(client, result["proposed"])
    assert saved["verified"] == {
        "status": "partial",
        "unmeasured": ["resend_reasoning"],
        "ran_at": result["ran_at"],
    }
    # Flipping the unmeasured field itself disagrees with the proposal: unverified.
    saved = await put_row(client, {**result["proposed"], "resend_reasoning": True})
    assert saved["verified"]["status"] == "unverified"
    assert saved["verified"]["unmeasured"] == ["resend_reasoning"]


async def test_route_never_writes_model_settings(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    fake_openai.reasoning_policy = REPLAY_DIAL
    await seed_model(app, vision=True, context_length=4096, max_output_tokens=1024)
    before = await settings_of(client)
    response = await client.post(wizard_url(), headers=as_admin() | JSON)
    assert response.status_code == 200
    assert response.json()["proposed"]["reasoning_shape"] == "dial"
    after = await settings_of(client)
    before.pop("verified"), after.pop("verified")  # the badge's ran_at moved, nothing else
    assert after == before
    assert after["reasoning_shape"] == "none"


async def test_route_404_for_unknown_endpoint_only(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    response = await client.post(wizard_url(endpoint_id="nope"), headers=as_admin() | JSON)
    assert response.status_code == 404
    assert fake_openai.requests == []
    empty_model = "/api/admin/endpoints/ep-1/models//wizard"
    response = await client.post(empty_model, headers=as_admin() | JSON)
    assert response.status_code in (404, 422)


async def test_route_403_for_non_admin(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    response = await client.post(wizard_url(), headers=as_user("bob") | JSON)
    assert response.status_code == 403
    assert fake_openai.requests == []  # nothing was measured on their behalf
    assert (await stored_run(app)) is None


async def test_route_is_never_500_on_upstream_misbehaviour(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    fake_openai.down = True
    response = await client.post(wizard_url(), headers=as_admin() | JSON)
    assert response.status_code == 200
    assert response.json()["report"]["steps"][0]["status"] == "fail"

    fake_openai.down = False
    fake_openai.fail_status = 500
    response = await client.post(wizard_url(), headers=as_admin() | JSON)
    assert response.status_code == 200
    by_id = {s["id"]: s["status"] for s in response.json()["report"]["steps"]}
    assert by_id["reachability"] == "pass" and by_id["cap"] == "fail"
    assert response.json()["proposed"] is None


async def test_a_step_bug_is_still_a_200_and_still_stores_the_run(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route's promise end to end: an internal error inside a step is a
    report, not a 500 — and the admin still gets a stored run to look at."""
    fake_openai.reasoning_policy = GEMMA
    await seed_model(app)

    async def boom(self: Any) -> None:
        raise RuntimeError("scripted step bug")

    monkeypatch.setattr(wizard_module._Run, "_shape", boom)
    response = await client.post(wizard_url(), headers=as_admin() | JSON)
    assert response.status_code == 200, response.text
    by_id = {s["id"]: s["status"] for s in response.json()["report"]["steps"]}
    assert by_id["shape"] == "inconclusive" and by_id["cap"] == "pass"
    assert response.json()["proposed"] is None
    run = await stored_run(app)
    assert run is not None and run["proposed"] is None


async def test_an_unprobed_configured_cap_name_is_a_200_with_a_flag(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """``output_cap_param`` is free text; a third name (or a typo) must not
    take the route down and lose the run."""
    fake_openai.reasoning_policy = GEMMA
    await seed_model(app)
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("UPDATE endpoints SET output_cap_param = 'max_new_tokens'")
        await db.commit()
    finally:
        await db.close()
    response = await client.post(wizard_url(), headers=as_admin() | JSON)
    assert response.status_code == 200, response.text
    flags = response.json()["report"]["endpoint_flags"]
    assert [f["field"] for f in flags] == ["output_cap_param"]
    assert flags[0]["configured"] == "max_new_tokens" and flags[0]["measured"] == "max_tokens"
    assert (await stored_run(app)) is not None


async def test_progress_is_pollable_while_the_run_is_in_flight(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run takes minutes, so the page polls the steps that have LANDED —
    id/status/detail only, no evidence — and stops seeing a run once it ends.
    Nothing about progress is persisted. M5.7: while running the response
    carries ``started_at`` and no ``run``; once it ends, ``run`` is the
    STORED report in the POST's shape, so a page that left mid-run reads the
    result from the same route it was polling."""
    fake_openai.reasoning_policy = GEMMA
    await seed_model(app)
    reached_usage = asyncio.Event()
    release = asyncio.Event()

    async def gated_usage(self: Any) -> None:
        reached_usage.set()
        await release.wait()
        self.steps["usage"] = wizard_module.Step("usage", "info", "gated by the test")

    monkeypatch.setattr(wizard_module._Run, "_usage", gated_usage)
    run = asyncio.create_task(client.post(wizard_url(), headers=as_admin() | JSON))
    try:
        await asyncio.wait_for(reached_usage.wait(), 5)
        response = await client.get(wizard_url(), headers=as_admin())
        assert response.status_code == 200, response.text
        progress = response.json()
        assert progress["running"] is True
        assert progress["run"] is None
        assert isinstance(progress["started_at"], str) and progress["started_at"].endswith("+00:00")
        assert [step["id"] for step in progress["steps"]] == ["reachability", "cap"]
        assert all(set(step) == {"id", "status", "detail"} for step in progress["steps"])
        assert progress["steps"][0]["status"] == "pass"
    finally:
        release.set()
    landed = await run
    assert landed.status_code == 200
    # The run is over: no progress to report, and none was stored — but the
    # stored REPORT rides the same route now, in the POST's exact shape.
    after = (await client.get(wizard_url(), headers=as_admin())).json()
    assert after["running"] is False and after["started_at"] is None and after["steps"] == []
    assert after["run"] == landed.json()
    stored = await stored_run(app)
    assert stored is not None and "running" not in stored


async def test_progress_route_gates_and_404s_like_the_run_route(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    assert (await client.get(wizard_url(), headers=as_user("bob"))).status_code == 403
    assert (await client.get(wizard_url(endpoint_id="nope"), headers=as_admin())).status_code == 404
    # A model with no row and no run: a valid question with an empty answer.
    response = await client.get(wizard_url(model="fresh"), headers=as_admin())
    assert response.status_code == 200
    assert response.json() == {"running": False, "started_at": None, "steps": [], "run": None}


async def test_progress_callback_sees_each_step_as_it_lands(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    fake.reasoning_policy = GEMMA
    seen: list[list[str]] = []
    result = await wizard(
        upstream_client, on_step=lambda steps: seen.append([s["id"] for s in steps])
    )
    assert seen[0] == ["reachability"]
    assert seen[-1] == ["reachability", "cap", "usage", "shape", "vision", "replay"]
    # Monotonic: a step never disappears, and each snapshot adds exactly one.
    assert all(later[: len(earlier)] == earlier for earlier, later in pairwise(seen))
    assert [len(snapshot) for snapshot in seen] == list(range(1, len(seen) + 1))
    assert result["proposed"] is not None


async def test_a_broken_progress_sink_does_not_change_the_run(
    fake: FakeOpenAI, upstream_client: httpx.AsyncClient
) -> None:
    def boom(steps: list[dict[str, str]]) -> None:
        raise RuntimeError("progress sink is broken")

    fake.reasoning_policy = GEMMA
    result = await wizard(upstream_client, on_step=boom)
    assert statuses(result)["shape"] == "pass"
    assert result["proposed"] is not None


async def test_endpoint_delete_cascades_the_runs(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    fake_openai.reasoning_policy = GEMMA
    await seed_model(app)
    await client.post(wizard_url(), headers=as_admin() | JSON)
    assert (await stored_run(app)) is not None
    response = await client.delete("/api/admin/endpoints/ep-1", headers=as_admin() | JSON)
    assert response.status_code == 204
    assert (await stored_run(app)) is None


async def test_route_logs_metadata_only(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_openai.reasoning_policy = GEMMA
    await seed_model(app)
    with caplog.at_level(logging.INFO, logger="bungalow"):
        response = await client.post(wizard_url(), headers=as_admin() | JSON)
    assert response.status_code == 200
    lines = [r.getMessage() for r in caplog.records if r.name.startswith("bungalow")]
    wizard_lines = [line for line in lines if line.startswith("wizard ")]
    assert len(wizard_lines) == 1
    assert "endpoint=ep-1" in wizard_lines[0]
    assert "model=test-model" in wizard_lines[0]
    assert "shape=pass" in wizard_lines[0]
    assert f"requests={FULL_RUN_REQUESTS}" in wizard_lines[0]
    joined = "\n".join(lines)
    for text in (SHAPE_PROMPT, CAP_PROMPT, VISION_PROMPT, COUNTING, "thinkthink", "Red."):
        assert text not in joined
    assert image_data_url((220, 20, 20)).split(",", 1)[1] not in joined

    # The failure path logs no upstream body either.
    caplog.clear()
    fake_openai.fail_status = 400
    with caplog.at_level(logging.INFO, logger="bungalow"):
        response = await client.post(wizard_url(), headers=as_admin() | JSON)
    assert response.status_code == 200
    joined = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("bungalow"))
    assert "scripted failure" not in joined
    assert "cap=fail" in joined
