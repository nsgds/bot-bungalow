"""Per-model reasoning config: the struct's types and validation, the
shipped preset catalogue, level resolution, and the derived ``verified`` badge.

A ``model_settings`` row carries five struct columns — ``reasoning_shape``
(``switch`` | ``dial`` | ``none``), ``reasoning_levels`` (JSON list of level
ids, in order), ``reasoning_default`` (a level id), ``reasoning_fragments``
(JSON object level → request-body fragment) and ``resend_reasoning``. The
admin PUT and migration 006 write it (M3.5's bulk preset apply was removed
in M4); the send path resolves a level to its fragment through it. One validator here keeps a
row the send path cannot resolve out of the table.

Presets are templates: picking one COPIES its values into the struct. There
is no endpoint-level default and no inheritance.
"""

import copy
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from bungalow import attachments
from bungalow.log import logger

SHAPES: tuple[str, ...] = ("switch", "dial", "none")
SWITCH_LEVELS: tuple[str, ...] = ("off", "on")
NONE_LEVELS: tuple[str, ...] = ("on", "off")
# A level id is persisted on every message row and composer pref, so it is
# bounded like any other persisted string.
LEVEL_ID_MAX_CHARS = 64
# A fragment is merged OVER the outgoing request body, so these keys are
# refused at write time: they name the pinned model, the conversation, the
# transport, the output cap the context-fit clamp computes and the tools
# (the legacy function-calling pair included: either would put definitions
# into the prompt behind the app's back). The admin UI's per-level fragment
# box is free-text JSON, so "the admin typed it" is not a guarantee the pin
# still holds.
TOOL_KEYS: tuple[str, ...] = (
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "functions",
    "function_call",
)
RESERVED_FRAGMENT_KEYS: tuple[str, ...] = (
    "model",
    "messages",
    "stream",
    "stream_options",
    "n",
    "max_tokens",
    "max_completion_tokens",
    *TOOL_KEYS,
)
STRUCT_FIELDS: tuple[str, ...] = (
    "reasoning_shape",
    "reasoning_levels",
    "reasoning_default",
    "reasoning_fragments",
    "resend_reasoning",
)
# The struct plus the capabilities: what a wizard proposal carries (a run
# from before a step has no key for it; see derive_verified).
CAPABILITY_FIELDS: tuple[str, ...] = ("vision", "tools", "tool_pictures")
MEASURED_FIELDS: tuple[str, ...] = (*STRUCT_FIELDS, *CAPABILITY_FIELDS)
# Capabilities a later wizard step added: an older proposal lacks the key.
LATER_FIELDS: tuple[str, ...] = ("tools", "tool_pictures")
# What the badge compares: the measured CAPABILITIES. ``reasoning_default`` is
# out — a preference the admin is invited to override, not a capability
# the wizard discovered; with it in, correctly configured rows read
# "unverified" the day after shipping. (M4 reported the difference beside the
# badge as ``default_differs``; M5.1 dropped it — a legal preference is not a
# remark worth pinning on a correctly configured row.)
BADGE_FIELDS: tuple[str, ...] = tuple(f for f in MEASURED_FIELDS if f != "reasoning_default")


class InvalidStruct(ValueError):
    """The struct cannot be resolved by the send path. A ``ValueError`` so a
    pydantic validator raising it maps to a 422."""


@dataclass(frozen=True)
class ReasoningConfig:
    """A validated struct. ``fragments`` maps every level in ``levels`` to a
    request-body fragment (a JSON object)."""

    shape: str
    levels: tuple[str, ...]
    default: str
    fragments: dict[str, dict[str, Any]]
    resend_reasoning: bool

    def wire(self) -> dict[str, Any]:
        """The user-facing ``reasoning`` object: ``{shape, levels, default}``."""
        return {"shape": self.shape, "levels": list(self.levels), "default": self.default}

    def values(self) -> dict[str, Any]:
        """The five struct fields as Python values — the preset / admin API shape."""
        return {
            "reasoning_shape": self.shape,
            "reasoning_levels": list(self.levels),
            "reasoning_default": self.default,
            "reasoning_fragments": copy.deepcopy(self.fragments),
            "resend_reasoning": self.resend_reasoning,
        }

    def columns(self) -> dict[str, Any]:
        """The five columns as stored: JSON text for the list and the object,
        an integer for the flag."""
        return {
            "reasoning_shape": self.shape,
            "reasoning_levels": json.dumps(list(self.levels)),
            "reasoning_default": self.default,
            "reasoning_fragments": json.dumps(self.fragments, sort_keys=True),
            "resend_reasoning": int(self.resend_reasoning),
        }


def _parsed(value: Any) -> Any:
    # Row columns arrive as JSON text; API bodies and presets as values.
    if isinstance(value, str):
        return json.loads(value)
    return value


def validate_struct(values: Mapping[str, Any]) -> ReasoningConfig:
    """Validate the five struct fields (``STRUCT_FIELDS``; JSON text accepted
    for the list and the object) and return the config. Raises
    ``InvalidStruct`` naming the rule broken:

    - ``reasoning_shape`` is one of ``switch`` / ``dial`` / ``none``;
    - ``reasoning_levels`` is a non-empty list of distinct, non-empty level
      ids of at most ``LEVEL_ID_MAX_CHARS`` characters — exactly
      ``["off", "on"]`` for ``switch``, exactly one of ``on`` / ``off`` for
      ``none``, two or more for ``dial``;
    - ``reasoning_default`` is one of the levels;
    - ``reasoning_fragments`` is an object with an object fragment for every
      level (a fragment for an unknown level is kept, not refused), and no
      fragment sets one of ``RESERVED_FRAGMENT_KEYS``, nor one of
      ``TOOL_KEYS`` inside its ``chat_template_kwargs``;
    - ``resend_reasoning`` is a boolean (0/1 from a row accepted).
    """
    shape = values.get("reasoning_shape")
    if shape not in SHAPES:
        raise InvalidStruct(f"reasoning_shape must be one of: {', '.join(SHAPES)}")
    try:
        levels_raw = _parsed(values.get("reasoning_levels"))
        fragments_raw = _parsed(values.get("reasoning_fragments"))
    except ValueError as exc:
        raise InvalidStruct("reasoning_levels and reasoning_fragments must be JSON") from exc
    if not isinstance(levels_raw, list) or not levels_raw:
        raise InvalidStruct("reasoning_levels must be a non-empty list of level ids")
    for level in levels_raw:
        if not isinstance(level, str) or not level or len(level) > LEVEL_ID_MAX_CHARS:
            raise InvalidStruct(
                f"every reasoning level must be a non-empty string of at most"
                f" {LEVEL_ID_MAX_CHARS} characters"
            )
    levels = tuple(levels_raw)
    if len(set(levels)) != len(levels):
        raise InvalidStruct("reasoning_levels must not repeat a level")
    if shape == "switch" and levels != SWITCH_LEVELS:
        raise InvalidStruct('a switch has exactly the levels ["off", "on"]')
    if shape == "none" and (len(levels) != 1 or levels[0] not in NONE_LEVELS):
        raise InvalidStruct('shape none has exactly one level, "on" or "off"')
    if shape == "dial" and len(levels) < 2:
        raise InvalidStruct("a dial has at least two levels")
    default = values.get("reasoning_default")
    if not isinstance(default, str) or default not in levels:
        raise InvalidStruct(f"reasoning_default must be one of the levels: {', '.join(levels)}")
    if not isinstance(fragments_raw, dict):
        raise InvalidStruct("reasoning_fragments must be an object keyed by level")
    for level in levels:
        if not isinstance(fragments_raw.get(level), dict):
            raise InvalidStruct(f"reasoning_fragments needs an object fragment for level {level!r}")
    # Checked on every fragment, not just the listed levels: an unlisted one
    # becomes live the moment the levels change.
    for level, fragment in fragments_raw.items():
        if not isinstance(fragment, dict):
            continue
        for key in RESERVED_FRAGMENT_KEYS:
            if key in fragment:
                raise InvalidStruct(
                    f"a reasoning fragment must not set {key!r} (level {level!r}): fragments are"
                    " merged over the request body, and that key names the pinned model, the"
                    " conversation, the transport, the output cap or the tools"
                )
        # llama.cpp hands chat_template_kwargs to the template as variables,
        # so a tools key there would put definitions into the prompt too.
        template_kwargs = fragment.get("chat_template_kwargs")
        if isinstance(template_kwargs, dict):
            for key in TOOL_KEYS:
                if key in template_kwargs:
                    raise InvalidStruct(
                        f"a reasoning fragment must not set {key!r} inside"
                        f" 'chat_template_kwargs' (level {level!r}): the template reads it as"
                        " the tools"
                    )
    resend = values.get("resend_reasoning", False)
    if isinstance(resend, bool):
        pass
    elif isinstance(resend, int) and resend in (0, 1):
        resend = bool(resend)
    else:
        raise InvalidStruct("resend_reasoning must be a boolean")
    return ReasoningConfig(
        shape=shape,
        levels=levels,
        default=default,
        fragments=copy.deepcopy(fragments_raw),
        resend_reasoning=resend,
    )


# --- presets -------------------------------------------------------------------


@dataclass(frozen=True)
class ReasoningPreset:
    id: str
    label: str
    description: str
    values: dict[str, Any]


def _switch(key: str, off: Any, on: Any, *, nested: bool = True) -> dict[str, Any]:
    if nested:
        return {
            "off": {"chat_template_kwargs": {key: off}},
            "on": {"chat_template_kwargs": {key: on}},
        }
    return {"off": {key: off}, "on": {key: on}}


def _dial(levels: tuple[str, ...], key: str) -> dict[str, Any]:
    return {level: {key: level} for level in levels}


PRESETS: tuple[ReasoningPreset, ...] = (
    ReasoningPreset(
        id="switch_enable_thinking",
        label="Switch — enable_thinking",
        description=(
            "A Reasoning checkbox sending chat_template_kwargs.enable_thinking"
            " true/false (vLLM / SGLang style); starts off."
        ),
        values={
            "reasoning_shape": "switch",
            "reasoning_levels": ["off", "on"],
            "reasoning_default": "off",
            "reasoning_fragments": _switch("enable_thinking", False, True),
            "resend_reasoning": False,
        },
    ),
    ReasoningPreset(
        id="dial_reasoning_effort",
        label="Dial — reasoning_effort low/medium/high",
        description=(
            "A Reasoning effort select sending the top-level reasoning_effort field"
            " (harmony / gpt-oss style); no off; starts at medium."
        ),
        values={
            "reasoning_shape": "dial",
            "reasoning_levels": ["low", "medium", "high"],
            "reasoning_default": "medium",
            "reasoning_fragments": _dial(("low", "medium", "high"), "reasoning_effort"),
            "resend_reasoning": False,
        },
    ),
    ReasoningPreset(
        id="dial_reasoning_effort_replay",
        label="Dial + replay prior reasoning",
        # Starts at medium like the plain dial — the two presets differ
        # only in replay. High seeded every new conversation on a row made
        # from this preset with the most expensive combination the app has
        # (high effort AND replayed traces); an admin who wants high sets it
        # on the row.
        description=(
            "The reasoning_effort dial starting at medium, with every stored trace"
            " replayed as reasoning_content in the history, for templates that"
            " render prior reasoning back into the prompt."
        ),
        values={
            "reasoning_shape": "dial",
            "reasoning_levels": ["low", "medium", "high"],
            "reasoning_default": "medium",
            "reasoning_fragments": _dial(("low", "medium", "high"), "reasoning_effort"),
            "resend_reasoning": True,
        },
    ),
    ReasoningPreset(
        id="always_on",
        label="Always on (no control)",
        description=(
            "No composer control; every request goes out plain and the model"
            " reasons as it likes. The shipped default for a new row."
        ),
        values={
            "reasoning_shape": "none",
            "reasoning_levels": ["on"],
            "reasoning_default": "on",
            "reasoning_fragments": {"on": {}},
            "resend_reasoning": False,
        },
    ),
    ReasoningPreset(
        id="no_reasoning",
        label="No reasoning",
        description=(
            "No composer control; every request goes out plain for a model observed not to reason."
        ),
        values={
            "reasoning_shape": "none",
            "reasoning_levels": ["off"],
            "reasoning_default": "off",
            "reasoning_fragments": {"off": {}},
            "resend_reasoning": False,
        },
    ),
)
PRESETS_BY_ID: dict[str, ReasoningPreset] = {preset.id: preset for preset in PRESETS}


def preset_values(preset_id: str) -> dict[str, Any]:
    """A fresh copy of a preset's five fields; ``KeyError`` for an unknown id."""
    return copy.deepcopy(PRESETS_BY_ID[preset_id].values)


def presets_out() -> list[dict[str, Any]]:
    """The catalogue as ``GET /api/admin/reasoning-presets`` serves it."""
    return [
        {
            "id": preset.id,
            "label": preset.label,
            "description": preset.description,
            "values": copy.deepcopy(preset.values),
        }
        for preset in PRESETS
    ]


ALWAYS_ON: ReasoningConfig = validate_struct(preset_values("always_on"))


# --- rows and levels -------------------------------------------------------------


def _field(row: Mapping[str, Any], key: str, default: Any = None) -> Any:
    # Rows arrive as dicts or sqlite Rows; the latter raise IndexError, not
    # KeyError, and have no .get().
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def config_from_row(row: Mapping[str, Any]) -> ReasoningConfig:
    """The config of a ``model_settings`` row (a mapping of its columns).

    A row the validator refuses — reachable by editing the database by hand,
    not through the API, whose writers all validate — degrades to
    ``ALWAYS_ON`` with one metadata-only warning naming the row: bad admin
    data must not break sends or the picker.
    """
    values = {field: _field(row, field) for field in STRUCT_FIELDS}
    try:
        return validate_struct(values)
    except (InvalidStruct, TypeError) as exc:
        logger.warning(
            "ignoring invalid reasoning config: model_settings id=%s (%s)",
            _field(row, "id"),
            type(exc).__name__,
        )
        return ALWAYS_ON


def lowest_level(config: ReasoningConfig) -> str:
    """The level that spends the least of the output cap thinking:
    a switch's ``off``, a dial's first level (lowest by the ordering
    convention the wizard proposes and the admin keeps), a none-shape row's
    single level. What machine-to-machine work — compaction — runs at: the
    row's ``reasoning_default`` is a CHAT preference, and a model that
    thinks hard can spend the whole output cap on its trace and leave a
    summary that is refused as truncated, where the same conversation at
    its lowest level summarizes completely in a fraction of the cap. The
    idiom ``wizard._vision_fragment`` already uses; ``contextprobe`` takes
    the neighbouring rule — ``off`` when the row has it, plain otherwise."""
    if config.shape == "switch" and "off" in config.levels:
        return "off"
    return config.levels[0]


def effective_level(config: ReasoningConfig, stored: object) -> tuple[str, bool]:
    """Resolve a stored preference to ``(level, stale)``: the stored id when
    it is one of the config's levels; the default when it is absent or
    null; the default flagged ``stale`` when it names a level the row no
    longer has (a pre-M3.5 row, or one the wizard reclassified)."""
    if stored is None:
        return config.default, False
    if isinstance(stored, str) and stored in config.levels:
        return stored, False
    return config.default, True


# --- the derived verified badge ---------------------------------------------------


def _capabilities(
    config: ReasoningConfig, flags: Mapping[str, object], fields: tuple[str, ...]
) -> dict[str, Any]:
    values = {**config.values(), **{name: bool(flags[name]) for name in CAPABILITY_FIELDS}}
    return {field: values[field] for field in fields}


def derive_verified(row: Mapping[str, Any], run: Mapping[str, Any] | None) -> dict[str, Any]:
    """``{status, unmeasured, ran_at}`` for a settings row
    against its ``wizard_runs`` row (None when there is none). ``verified``
    iff the run holds a proposal whose ``BADGE_FIELDS`` — shape, levels,
    fragments, ``resend_reasoning``, ``vision``, ``tools``,
    ``tool_pictures``; NOT ``reasoning_default`` — equal the row's, the row
    counts a picture at no less than the proposal's measured
    ``picture_tokens`` (``attachments.picture_cost``; a higher figure is a
    safe one), and its ``unmeasured`` list is empty; ``partial`` when they
    agree but the list is not; ``unverified`` otherwise — no run, no
    proposal (a migrated row), or a proposal that disagrees. A proposal
    from before the tools step has no ``tools`` key (nor one from before
    the picture step a ``tool_pictures`` key): it is compared without it
    and the field joins its unmeasured list, so an old run reads
    ``partial``, never ``verified`` on a missing key read as False.
    Nothing is stored: an edit to a capability field (or the cost) or a
    re-run un-badges by construction.
    """
    ran_at = _field(run, "ran_at") if run is not None else None
    proposed_raw = _field(run, "proposed") if run is not None else None
    unmeasured: list[str] = []
    proposed: Any = None
    try:
        parsed_unmeasured = _parsed(_field(run, "unmeasured")) if run is not None else None
        if isinstance(parsed_unmeasured, list):
            unmeasured = [str(item) for item in parsed_unmeasured]
        proposed = _parsed(proposed_raw) if proposed_raw is not None else None
    except ValueError:
        # An unreadable column (a hand-edited run row) proves nothing.
        proposed = None
    status = "unverified"
    if isinstance(proposed, dict):
        missing = [name for name in LATER_FIELDS if name not in proposed]
        fields = tuple(field for field in BADGE_FIELDS if field not in missing)
        unmeasured.extend(name for name in missing if name not in unmeasured)
        try:
            proposal = validate_struct(proposed)
        except (InvalidStruct, TypeError):
            proposal = None
        if proposal is not None:
            config = config_from_row(row)
            measured = {name: proposed.get(name) for name in CAPABILITY_FIELDS}
            held = {name: _field(row, name) for name in CAPABILITY_FIELDS}
            cost = proposed.get("picture_tokens")
            undercounted = (
                isinstance(cost, int)
                and not isinstance(cost, bool)
                and cost > attachments.picture_cost(row)
            )
            if not undercounted and _capabilities(proposal, measured, fields) == _capabilities(
                config, held, fields
            ):
                status = "verified" if not unmeasured else "partial"
    return {
        "status": status,
        "unmeasured": unmeasured,
        "ran_at": ran_at,
    }
