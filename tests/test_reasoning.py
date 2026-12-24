"""M3.5 reasoning config unit contract: the shipped preset catalogue, the
struct validator's rules, row parsing (and its degrade), level resolution,
the derived ``verified`` badge, and ``upstream.fragment_for_level``."""

import json
import logging
from collections.abc import Sequence
from typing import Any

import pytest

from bungalow import reasoning
from bungalow.reasoning import (
    ALWAYS_ON,
    LEVEL_ID_MAX_CHARS,
    PRESETS,
    InvalidStruct,
    ReasoningConfig,
    config_from_row,
    derive_verified,
    effective_level,
    preset_values,
    presets_out,
    validate_struct,
)
from bungalow.upstream import fragment_for_level

SWITCH_FRAGMENTS = {
    "off": {"chat_template_kwargs": {"enable_thinking": False}},
    "on": {"chat_template_kwargs": {"enable_thinking": True}},
}
DIAL_FRAGMENTS = {
    "low": {"reasoning_effort": "low"},
    "medium": {"reasoning_effort": "medium"},
    "high": {"reasoning_effort": "high"},
}


def struct(**overrides: Any) -> dict[str, Any]:
    values = preset_values("switch_enable_thinking")
    values.update(overrides)
    return values


def row_of(values: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """A model_settings row as the DB serves it: JSON text columns."""
    return {"id": "ms-1", "vision": 0, **validate_struct(values).columns(), **extra}


# --- the catalogue -----------------------------------------------------------


def test_catalogue_ids_and_values_are_the_contract() -> None:
    assert [p.id for p in PRESETS] == [
        "switch_enable_thinking",
        "dial_reasoning_effort",
        "dial_reasoning_effort_replay",
        "always_on",
        "no_reasoning",
    ]
    assert preset_values("switch_enable_thinking") == {
        "reasoning_shape": "switch",
        "reasoning_levels": ["off", "on"],
        "reasoning_default": "off",
        "reasoning_fragments": SWITCH_FRAGMENTS,
        "resend_reasoning": False,
    }
    assert preset_values("dial_reasoning_effort") == {
        "reasoning_shape": "dial",
        "reasoning_levels": ["low", "medium", "high"],
        "reasoning_default": "medium",
        "reasoning_fragments": DIAL_FRAGMENTS,
        "resend_reasoning": False,
    }
    # The replay preset differs from the plain dial in replay ONLY —
    # the same medium default (it seeded high before).
    assert preset_values("dial_reasoning_effort_replay") == {
        **preset_values("dial_reasoning_effort"),
        "resend_reasoning": True,
    }
    assert preset_values("dial_reasoning_effort_replay")["reasoning_default"] == "medium"
    assert preset_values("always_on") == {
        "reasoning_shape": "none",
        "reasoning_levels": ["on"],
        "reasoning_default": "on",
        "reasoning_fragments": {"on": {}},
        "resend_reasoning": False,
    }
    assert preset_values("no_reasoning") == {
        "reasoning_shape": "none",
        "reasoning_levels": ["off"],
        "reasoning_default": "off",
        "reasoning_fragments": {"off": {}},
        "resend_reasoning": False,
    }
    for preset in PRESETS:  # every shipped preset passes its own validator
        validate_struct(preset.values)
    assert ALWAYS_ON == validate_struct(preset_values("always_on"))


def test_catalogue_is_served_as_copies() -> None:
    served = presets_out()
    assert [entry["id"] for entry in served] == [p.id for p in PRESETS]
    assert set(served[0]) == {"id", "label", "description", "values"}
    assert all(entry["label"] and entry["description"] for entry in served)
    served[0]["values"]["reasoning_levels"].append("x")
    preset_values("switch_enable_thinking")["reasoning_fragments"]["on"]["extra"] = 1
    assert preset_values("switch_enable_thinking")["reasoning_levels"] == ["off", "on"]
    assert "extra" not in preset_values("switch_enable_thinking")["reasoning_fragments"]["on"]
    with pytest.raises(KeyError):
        preset_values("custom")  # a UI state, not a catalogue entry


# --- validate_struct ---------------------------------------------------------


def test_validate_returns_the_config_and_round_trips_through_columns() -> None:
    config = validate_struct(struct())
    assert config == ReasoningConfig(
        shape="switch",
        levels=("off", "on"),
        default="off",
        fragments=SWITCH_FRAGMENTS,
        resend_reasoning=False,
    )
    assert config.wire() == {"shape": "switch", "levels": ["off", "on"], "default": "off"}
    assert config.values() == struct()
    columns = config.columns()
    assert json.loads(columns["reasoning_levels"]) == ["off", "on"]
    assert json.loads(columns["reasoning_fragments"]) == SWITCH_FRAGMENTS
    assert columns["resend_reasoning"] == 0
    assert validate_struct(columns) == config  # JSON text columns parse back
    assert validate_struct({**columns, "resend_reasoning": 1}).resend_reasoning is True


@pytest.mark.parametrize(
    ("values", "message"),
    [
        (struct(reasoning_shape="toggle"), "reasoning_shape"),
        (struct(reasoning_default="high"), "reasoning_default"),
        (struct(reasoning_fragments={"on": SWITCH_FRAGMENTS["on"]}), "fragment for level 'off'"),
        (struct(reasoning_fragments={**SWITCH_FRAGMENTS, "off": "no"}), "fragment for level 'off'"),
        (struct(reasoning_fragments=[]), "object keyed by level"),
        (struct(reasoning_levels=["on", "off"]), "exactly the levels"),
        (struct(reasoning_levels=["off", "on", "max"]), "exactly the levels"),
        (struct(reasoning_levels=[]), "non-empty list"),
        (struct(reasoning_levels="off,on"), "must be JSON"),
        (struct(reasoning_levels=["off", ""]), "non-empty string"),
        (struct(reasoning_levels=["off", "o" * (LEVEL_ID_MAX_CHARS + 1)]), "non-empty string"),
        (struct(reasoning_levels=["off", 1]), "non-empty string"),
        (struct(resend_reasoning="yes"), "resend_reasoning"),
        (struct(resend_reasoning=2), "resend_reasoning"),
        (
            {
                **preset_values("always_on"),
                "reasoning_levels": ["on", "off"],
                "reasoning_fragments": {"on": {}, "off": {}},
            },
            "exactly one level",
        ),
        (
            {
                **preset_values("always_on"),
                "reasoning_levels": ["max"],
                "reasoning_default": "max",
                "reasoning_fragments": {"max": {}},
            },
            "exactly one level",
        ),
        (
            {
                **preset_values("dial_reasoning_effort"),
                "reasoning_levels": ["high"],
                "reasoning_default": "high",
            },
            "at least two levels",
        ),
        (
            {
                **preset_values("dial_reasoning_effort"),
                "reasoning_levels": ["low", "low"],
                "reasoning_default": "low",
            },
            "must not repeat",
        ),
        ({}, "reasoning_shape"),
    ],
)
def test_validate_refuses_with_the_rule_named(values: dict[str, Any], message: str) -> None:
    with pytest.raises(InvalidStruct, match=message):
        validate_struct(values)
    assert issubclass(InvalidStruct, ValueError)  # pydantic maps it to a 422


def test_validate_custom_shapes() -> None:
    # A dial of any ids, a none with a custom single fragment, a fragment for
    # a level the struct does not have (kept, not refused), a switch with
    # hand-edited fragments.
    dial = validate_struct(
        {
            "reasoning_shape": "dial",
            "reasoning_levels": ["a", "b"],
            "reasoning_default": "b",
            "reasoning_fragments": {"a": {"x": 1}, "b": {"x": 2}, "zzz": {"stale": True}},
            "resend_reasoning": True,
        }
    )
    assert dial.levels == ("a", "b") and dial.default == "b" and dial.resend_reasoning is True
    assert dial.fragments["zzz"] == {"stale": True}
    custom_none = validate_struct(
        {
            "reasoning_shape": "none",
            "reasoning_levels": ["off"],
            "reasoning_default": "off",
            "reasoning_fragments": {"off": {"chat_template_kwargs": {"enable_thinking": False}}},
            "resend_reasoning": False,
        }
    )
    assert custom_none.fragments["off"] == {"chat_template_kwargs": {"enable_thinking": False}}
    top_level = {"off": {"enable_thinking": False}, "on": {"enable_thinking": True}}
    switch = validate_struct(struct(reasoning_fragments=top_level))
    assert switch.fragments["on"] == {"enable_thinking": True}


def test_validate_copies_its_input() -> None:
    values = struct()
    config = validate_struct(values)
    values["reasoning_fragments"]["on"]["chat_template_kwargs"]["enable_thinking"] = "mutated"
    assert config.fragments["on"] == SWITCH_FRAGMENTS["on"]
    config.values()["reasoning_fragments"]["on"]["mutated"] = True
    assert "mutated" not in config.fragments["on"]


# --- rows --------------------------------------------------------------------


def test_config_from_row_reads_json_columns() -> None:
    row = row_of(preset_values("dial_reasoning_effort_replay"))
    config = config_from_row(row)
    assert config.shape == "dial"
    assert config.levels == ("low", "medium", "high")
    assert config.default == "medium"  # M5.9: the replay preset seeds medium
    assert config.resend_reasoning is True
    assert config.fragments == DIAL_FRAGMENTS


def test_config_from_row_degrades_to_always_on_with_one_scrubbed_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Only reachable by hand-editing the DB; the send path and the picker
    # must keep working. Metadata only: the fragment text never reaches the log.
    row = row_of(struct())
    row["reasoning_fragments"] = '{"on": {"secret_key": "sk-in-a-fragment"}'  # broken JSON
    with caplog.at_level(logging.WARNING, logger="bungalow"):
        assert config_from_row(row) == ALWAYS_ON
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "ms-1" in message
    assert "secret_key" not in message and "sk-in-a-fragment" not in message

    # A row without the struct columns at all (a mapping built elsewhere)
    # degrades the same way.
    assert config_from_row({"model": "m", "context_length": 8192}) == ALWAYS_ON
    # A default outside the levels is the other hand-edit that would leave
    # the send path with no fragment to resolve.
    row = row_of(struct())
    row["reasoning_default"] = "max"
    assert config_from_row(row) == ALWAYS_ON


def test_effective_level() -> None:
    config = validate_struct(preset_values("dial_reasoning_effort"))
    assert effective_level(config, None) == ("medium", False)
    assert effective_level(config, "high") == ("high", False)
    assert effective_level(config, "low") == ("low", False)
    assert effective_level(config, "on") == ("medium", True)  # a switch row's pref, reclassified
    assert effective_level(config, "") == ("medium", True)
    assert effective_level(config, True) == ("medium", True)  # never a str-coerced id


# --- the derived verified badge ----------------------------------------------


def run_row(
    proposed: dict[str, Any] | None,
    unmeasured: Sequence[str] = (),
    ran_at: str | None = "t",
) -> dict[str, Any]:
    return {
        "endpoint_id": "e",
        "model": "m",
        "ran_at": ran_at,
        "report": "{}",
        "proposed": json.dumps(proposed) if proposed is not None else None,
        "unmeasured": json.dumps(list(unmeasured)),
    }


def test_badge_fields_are_the_capabilities_without_the_default() -> None:
    assert reasoning.MEASURED_FIELDS == (
        *reasoning.STRUCT_FIELDS,
        "vision",
        "tools",
        "tool_pictures",
    )
    assert reasoning.BADGE_FIELDS == (
        "reasoning_shape",
        "reasoning_levels",
        "reasoning_fragments",
        "resend_reasoning",
        "vision",
        "tools",
        "tool_pictures",
    )


def test_derive_verified_matrix() -> None:
    row = row_of(preset_values("switch_enable_thinking"), vision=1)
    proposal = {
        **preset_values("switch_enable_thinking"),
        "vision": True,
        "tools": False,
        "tool_pictures": False,
    }
    none = {"status": "unverified", "unmeasured": [], "ran_at": None}

    assert derive_verified(row, None) == none
    # Migration 006's row: a report, no proposal — never verified.
    assert derive_verified(row, run_row(None, ran_at=None)) == none
    assert derive_verified(row, run_row(proposal)) == {
        "status": "verified",
        "unmeasured": [],
        "ran_at": "t",
    }
    assert derive_verified(row, run_row(proposal, ["resend_reasoning"])) == {
        "status": "partial",
        "unmeasured": ["resend_reasoning"],
        "ran_at": "t",
    }
    # Any measured CAPABILITY disagreeing un-badges: vision, a fragment, the
    # replay flag — and context_length is not measured.
    assert derive_verified(row, run_row({**proposal, "vision": False}))["status"] == "unverified"
    assert (
        derive_verified(row, run_row({**proposal, "resend_reasoning": True}))["status"]
        == "unverified"
    )
    edited = {**proposal, "reasoning_fragments": {**SWITCH_FRAGMENTS, "on": {"enable_thinking": 1}}}
    assert derive_verified(row, run_row(edited)) == {
        "status": "unverified",
        "unmeasured": [],
        "ran_at": "t",
    }
    unmeasured_row = {**row, "context_length": 999}
    assert derive_verified(unmeasured_row, run_row(proposal))["status"] == "verified"
    # The default is a preference the admin may override — the badge
    # holds whatever the status: the default is a preference the admin may override.
    assert derive_verified(row, run_row({**proposal, "reasoning_default": "on"})) == {
        "status": "verified",
        "unmeasured": [],
        "ran_at": "t",
    }
    assert derive_verified(
        row, run_row({**proposal, "reasoning_default": "on"}, ["vision"])
    ) == {
        "status": "partial",
        "unmeasured": ["vision"],
        "ran_at": "t",
    }
    differing_default_and_fragment = {**edited, "reasoning_default": "on"}
    assert derive_verified(row, run_row(differing_default_and_fragment)) == {
        "status": "unverified",
        "unmeasured": [],
        "ran_at": "t",
    }
    # The row's edit side: an admin changing the row un-badges by construction.
    switched_row = row_of(preset_values("dial_reasoning_effort"), vision=1)
    switched = derive_verified(switched_row, run_row(proposal))
    assert switched["status"] == "unverified"
    # Garbage in the run row is unverified, never an exception.
    for garbage in (
        {**run_row(proposal), "proposed": "not json"},
        {**run_row(proposal), "proposed": "[]"},
        {**run_row(proposal), "unmeasured": "??"},
        run_row({**proposal, "reasoning_levels": ["on", "off"]}),
    ):
        assert derive_verified(row, garbage)["status"] == "unverified"


def test_tools_join_the_badge_and_an_old_run_reads_partial() -> None:
    values = preset_values("switch_enable_thinking")
    row = row_of(values, vision=1, tools=0)
    old = {**values, "vision": True}  # a run from before the tools step
    # Compared without tools (nor tool pictures, a later step still) and
    # reported as unmeasured — never verified on a missing key read as False,
    # never unverified on None against False.
    assert derive_verified(row, run_row(old)) == {
        "status": "partial",
        "unmeasured": ["tools", "tool_pictures"],
        "ran_at": "t",
    }
    # Listed once, beside what the run itself could not measure.
    assert derive_verified(row, run_row(old, ["tools", "vision"]))["unmeasured"] == [
        "tools",
        "vision",
        "tool_pictures",
    ]
    assert derive_verified(row, run_row(old, ["vision"]))["unmeasured"] == [
        "vision",
        "tools",
        "tool_pictures",
    ]
    # A hand-ticked Tools against an old run reads partial too.
    assert derive_verified({**row, "tools": 1}, run_row(old))["status"] == "partial"
    # With the keys the run is compared on them.
    current = {**old, "tool_pictures": False}
    assert derive_verified(row, run_row({**current, "tools": False}))["status"] == "verified"
    assert derive_verified({**row, "tools": 1}, run_row({**current, "tools": True})) == {
        "status": "verified",
        "unmeasured": [],
        "ran_at": "t",
    }
    assert derive_verified({**row, "tools": 1}, run_row({**current, "tools": False}))["status"] == (
        "unverified"
    )
    assert derive_verified(row, run_row({**current, "tools": True}))["status"] == "unverified"
    # A row without the columns reads False.
    bare = row_of(values, vision=1)
    assert derive_verified(bare, run_row({**current, "tools": False}))["status"] == "verified"
    # No proposal stays unverified with nothing added.
    assert derive_verified(row, run_row(None)) == {
        "status": "unverified",
        "unmeasured": [],
        "ran_at": "t",
    }


def test_tool_pictures_join_the_badge_and_a_run_from_before_the_step_reads_partial() -> None:
    values = preset_values("switch_enable_thinking")
    row = row_of(values, vision=1, tools=1, tool_pictures=0)
    before = {**values, "vision": True, "tools": True}  # a run from before the picture step
    assert derive_verified(row, run_row(before)) == {
        "status": "partial",
        "unmeasured": ["tool_pictures"],
        "ran_at": "t",
    }
    # A hand-ticked box against that run is compared without it: partial.
    assert derive_verified({**row, "tool_pictures": 1}, run_row(before))["status"] == "partial"
    # With the key, it is a capability like the others.
    measured = {**before, "tool_pictures": True, "picture_tokens": 3700}
    ticked = {**row, "tool_pictures": 1, "picture_tokens": 3700}
    assert derive_verified(ticked, run_row(measured)) == {
        "status": "verified",
        "unmeasured": [],
        "ran_at": "t",
    }
    assert derive_verified({**ticked, "tool_pictures": 0}, run_row(measured))["status"] == (
        "unverified"
    )
    assert (
        derive_verified(ticked, run_row({**measured, "tool_pictures": False}))["status"]
        == "unverified"
    )
    # The cost counts one way: a row counting pictures below the last
    # measurement (none counts 1,024) un-badges; a higher figure keeps it.
    for cost, status in ((None, "unverified"), (1024, "unverified"), (3699, "unverified")):
        held = {**ticked, "picture_tokens": cost}
        assert derive_verified(held, run_row(measured))["status"] == status
    for cost in (3700, 5000):
        held = {**ticked, "picture_tokens": cost}
        assert derive_verified(held, run_row(measured))["status"] == "verified"
    # A measurement under the floor is the floor: an unmeasured row agrees.
    floor = {**measured, "picture_tokens": 1024}
    assert derive_verified({**ticked, "picture_tokens": None}, run_row(floor))["status"] == (
        "verified"
    )
    # Nothing measured (a carried null) compares nothing.
    carried = {**measured, "picture_tokens": None}
    assert derive_verified({**ticked, "picture_tokens": None}, run_row(carried))["status"] == (
        "verified"
    )
    # Unmeasured this run: listed once.
    assert derive_verified(ticked, run_row(measured, ["tool_pictures"])) == {
        "status": "partial",
        "unmeasured": ["tool_pictures"],
        "ran_at": "t",
    }


# --- upstream.fragment_for_level ----------------------------------------------


def test_fragment_for_level() -> None:
    row = row_of(preset_values("switch_enable_thinking"))
    assert fragment_for_level(row, None) == {}
    assert fragment_for_level(row, "off") == SWITCH_FRAGMENTS["off"]
    assert fragment_for_level(row, "on") == SWITCH_FRAGMENTS["on"]
    fragment_for_level(row, "on")["chat_template_kwargs"]["enable_thinking"] = "mutated"
    assert fragment_for_level(row, "on") == SWITCH_FRAGMENTS["on"]  # a fresh copy each call
    with pytest.raises(ValueError, match="unknown reasoning level"):
        fragment_for_level(row, "medium")
    # A mapping without the struct (the wizard's row-less model) is a plain
    # request for None and Always on otherwise.
    assert fragment_for_level({"model": "m"}, None) == {}
    assert fragment_for_level({"model": "m"}, "on") == {}
    assert reasoning.ALWAYS_ON.fragments == {"on": {}}
