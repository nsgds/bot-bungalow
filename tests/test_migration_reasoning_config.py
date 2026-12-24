"""Migration 006 against a fixture database seeded with M1-shape rows: the
effective pair (a model override when non-NULL, the endpoint's otherwise)
classified in order — enable_thinking anywhere → switch/off, else
reasoning_effort anywhere → dial with the ON level as default, else always
on — every mapped row still enabled with a proposal-less ``wizard_runs`` row
holding the original pair, ``composer_prefs`` rewritten per shape over JSON
objects only, the M1 columns and the user reasoning default gone, and
``messages.reasoning_level`` added NULL."""

import json
import shutil
from pathlib import Path
from typing import Any

import aiosqlite

from bungalow import reasoning
from bungalow.db import MIGRATIONS_DIR, connect, run_migrations

ET_ON = '{"chat_template_kwargs": {"enable_thinking": true}}'
ET_OFF = '{"chat_template_kwargs": {"enable_thinking": false}}'
EFFORT_ON = '{"reasoning_effort": "high"}'
EFFORT_OFF = '{"reasoning_effort": "low"}'
NESTED_ON = '{"chat_template_kwargs": {"reasoning_effort": "high"}}'
NESTED_OFF = '{"chat_template_kwargs": {"reasoning_effort": "low"}}'

# (id, endpoint, model, on_override, off_override, enabled)
MODELS: list[tuple[str, str, str, str | None, str | None, int]] = [
    ("m_null", "e_et", "qwen", None, None, 1),  # NULL override → the endpoint pair
    ("m_replay", "e_et", "replay", NESTED_ON, NESTED_OFF, 1),  # nested effort on both columns
    ("m_minimal", "e_et", "mini", '{"reasoning_effort": "minimal"}', "{}", 1),
    ("m_empty", "e_et", "plain", "{}", "{}", 1),  # a '{}' override wins over the endpoint
    ("m_partial", "e_et", "half", EFFORT_ON, None, 1),  # OFF still inherits enable_thinking
    ("m_disabled", "e_et", "sleeping", None, None, 0),
    ("m_inert", "e_inert", "gemma", None, None, 1),
    ("m_off_only", "e_inert", "offswitch", "{}", '{"enable_thinking": false}', 1),
    ("m_broken", "e_inert", "broken", "not json", '["x"]', 1),
    ("m_top", "e_effort", "gpt", None, None, 1),
    ("m_nested_endpoint", "e_nested", "replay2", None, None, 1),
]
BY_MODEL = {model: (endpoint, on, off) for _, endpoint, model, on, off, _ in MODELS}


def _m1_prefs(reasoning: str, streaming: str, long_response: str) -> str:
    return (
        f'{{"reasoning": {reasoning}, "streaming": {streaming},'
        f' "long_response": {long_response}}}'
    )


# (id, endpoint, model, composer_prefs)
CONVERSATIONS: list[tuple[str, str, str, str | None]] = [
    ("c_switch_on", "e_et", "qwen", _m1_prefs("true", "false", "true")),
    ("c_switch_off", "e_et", "qwen", _m1_prefs("false", "true", "false")),
    ("c_switch_nokey", "e_et", "qwen", '{"streaming": true, "long_response": false}'),
    ("c_switch_weird", "e_et", "qwen", _m1_prefs("1", "true", "false")),
    ("c_dial", "e_et", "replay", _m1_prefs("true", "true", "false")),
    ("c_none", "e_inert", "gemma", _m1_prefs("true", "false", "false")),
    ("c_rowless", "e_et", "ghost", _m1_prefs("true", "true", "true")),
    ("c_bad", "e_et", "qwen", "not json"),
    ("c_array", "e_et", "qwen", "[1, 2]"),
    ("c_null", "e_et", "qwen", None),
]


async def _seed_m1_database(db_file: Path, tmp_path: Path) -> None:
    """A database at user_version 5 with M1-shape rows: 001–005 applied from
    a copy of the shipped files, then the fixture rows."""
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("00[1-5]_*.sql")):
        shutil.copy(file, older / file.name)
    await run_migrations(db_file, older)
    db = await connect(db_file)
    try:
        await db.execute(
            "INSERT INTO users (uid, username, is_seen_admin, last_seen) VALUES ('u', 'u', 0, 't')"
        )
        await db.execute(
            "INSERT INTO user_settings (uid, color_scheme, default_reasoning, default_streaming,"
            " default_long_response, updated_at) VALUES ('u', 'paper', 1, 0, 1, 't')"
        )
        for endpoint_id, on, off in [
            ("e_et", ET_ON, ET_OFF),
            ("e_inert", "{}", "{}"),
            ("e_effort", EFFORT_ON, EFFORT_OFF),
            ("e_nested", NESTED_ON, NESTED_OFF),
        ]:
            await db.execute(
                "INSERT INTO endpoints (id, name, base_url, reasoning_on_json,"
                " reasoning_off_json, created_at) VALUES (?, ?, 'http://x', ?, ?, 't')",
                (endpoint_id, endpoint_id, on, off),
            )
        for row_id, endpoint_id, model, on, off, enabled in MODELS:
            await db.execute(
                "INSERT INTO model_settings (id, endpoint_id, model, enabled, context_length,"
                " vision, reasoning_on_json, reasoning_off_json)"
                " VALUES (?, ?, ?, ?, 8192, 1, ?, ?)",
                (row_id, endpoint_id, model, enabled, on, off),
            )
        for conversation_id, endpoint_id, model, prefs in CONVERSATIONS:
            await db.execute(
                "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
                " updated_at, composer_prefs) VALUES (?, 'u', ?, ?, 't', 't', 't', ?)",
                (conversation_id, endpoint_id, model, prefs),
            )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, reasoning,"
            " reasoning_enabled, created_at) VALUES ('msg', 'c_switch_on', 'assistant', 'a',"
            " 'trace', 1, 't')"
        )
        await db.commit()
    finally:
        await db.close()


async def _columns(db: aiosqlite.Connection, table: str) -> list[str]:
    cursor = await db.execute(f"PRAGMA table_info({table})")
    return [row["name"] for row in await cursor.fetchall()]


async def _settings(db: aiosqlite.Connection) -> dict[str, dict[str, Any]]:
    cursor = await db.execute("SELECT * FROM model_settings")
    return {row["model"]: dict(row) for row in await cursor.fetchall()}


async def _runs(db: aiosqlite.Connection) -> dict[str, dict[str, Any]]:
    cursor = await db.execute("SELECT * FROM wizard_runs")
    return {row["model"]: dict(row) for row in await cursor.fetchall()}


async def _prefs(db: aiosqlite.Connection) -> dict[str, Any]:
    cursor = await db.execute("SELECT id, composer_prefs FROM conversations")
    return {
        row["id"]: (json.loads(row["composer_prefs"]) if row["composer_prefs"] else None)
        for row in await cursor.fetchall()
    }


def _values(row: dict[str, Any]) -> dict[str, Any]:
    return reasoning.config_from_row(row).values()


def _preset(preset_id: str, **overrides: Any) -> dict[str, Any]:
    return {**reasoning.preset_values(preset_id), **overrides}


async def test_migration_006_maps_m1_rows(tmp_path: Path) -> None:
    db_file = tmp_path / "t.db"
    await _seed_m1_database(db_file, tmp_path)
    await run_migrations(db_file)  # 001–005 already applied: every later migration runs

    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert int((await cursor.fetchone())[0]) == 25  # the runner goes to the latest

        # --- schema
        assert "reasoning_on_json" not in await _columns(db, "endpoints")
        assert "reasoning_off_json" not in await _columns(db, "endpoints")
        settings_columns = await _columns(db, "model_settings")
        assert "reasoning_on_json" not in settings_columns
        assert "reasoning_off_json" not in settings_columns
        assert set(reasoning.STRUCT_FIELDS) <= set(settings_columns)
        assert "default_reasoning" not in await _columns(db, "user_settings")
        assert "reasoning_level" in await _columns(db, "messages")
        assert await _columns(db, "wizard_runs") == [
            "endpoint_id",
            "model",
            "ran_at",
            "report",
            "proposed",
            "unmeasured",
        ]
        cursor = await db.execute("SELECT name FROM sqlite_temp_master")
        assert await cursor.fetchall() == []  # the mapping scratch table is gone

        # --- the mapping, per row
        rows = await _settings(db)
        switch = _preset("switch_enable_thinking")
        assert _values(rows["qwen"]) == switch  # NULL override → the endpoint pair
        assert _values(rows["sleeping"]) == switch
        assert _values(rows["half"]) == switch  # OFF inherits enable_thinking: ordered rule
        assert _values(rows["offswitch"]) == switch  # ON '{}' / OFF top-level enable_thinking
        dial = _preset("dial_reasoning_effort")
        assert _values(rows["replay"]) == {**dial, "reasoning_default": "high"}  # nested override
        assert _values(rows["replay2"]) == {**dial, "reasoning_default": "high"}  # nested endpoint
        assert _values(rows["gpt"]) == {**dial, "reasoning_default": "high"}  # top-level endpoint
        assert _values(rows["mini"]) == dial  # "minimal" is not a preset level → medium
        always_on = _preset("always_on")
        assert _values(rows["plain"]) == always_on  # '{}' override beats the endpoint pair
        assert _values(rows["gemma"]) == always_on  # inert endpoint
        assert _values(rows["broken"]) == always_on  # unreadable pair, migration not aborted
        # Enabled flags untouched, resend never proposed by a migration, the
        # other columns intact.
        assert {model: row["enabled"] for model, row in rows.items()} == {
            model: enabled for _, _, model, _, _, enabled in MODELS
        }
        assert all(row["resend_reasoning"] == 0 for row in rows.values())
        assert all(row["context_length"] == 8192 and row["vision"] == 1 for row in rows.values())

        # --- a proposal-less run per mapped row, holding the effective pair
        runs = await _runs(db)
        assert set(runs) == set(rows)
        for model, run in runs.items():
            assert run["endpoint_id"] == rows[model]["endpoint_id"]
            assert run["ran_at"] is None and run["proposed"] is None
            assert json.loads(run["unmeasured"]) == []
            assert reasoning.derive_verified(rows[model], run)["status"] == "unverified"
        migrated = {
            model: json.loads(run["report"])["migrated_from"] for model, run in runs.items()
        }
        assert migrated["qwen"] == {
            "on": json.loads(ET_ON),
            "off": json.loads(ET_OFF),
            "source": {"on": "endpoint", "off": "endpoint"},
            "mapped_to": "switch_enable_thinking",
        }
        assert migrated["replay"] == {
            "on": json.loads(NESTED_ON),
            "off": json.loads(NESTED_OFF),
            "source": {"on": "model_settings", "off": "model_settings"},
            "mapped_to": "dial_reasoning_effort",
        }
        assert migrated["half"] == {
            "on": json.loads(EFFORT_ON),
            "off": json.loads(ET_OFF),
            "source": {"on": "model_settings", "off": "endpoint"},
            "mapped_to": "switch_enable_thinking",
        }
        assert migrated["plain"]["on"] == {} and migrated["plain"]["off"] == {}
        assert migrated["plain"]["mapped_to"] == "always_on"
        assert migrated["broken"] == {  # what resolve_fragments sent for it: '{}'
            "on": {},
            "off": {},
            "source": {"on": "model_settings", "off": "model_settings"},
            "mapped_to": "always_on",
        }

        # --- composer_prefs, per shape, other keys untouched
        assert await _prefs(db) == {
            "c_switch_on": {"reasoning_level": "on", "streaming": False, "long_response": True},
            "c_switch_off": {"reasoning_level": "off", "streaming": True, "long_response": False},
            "c_switch_nokey": {"streaming": True, "long_response": False},
            "c_switch_weird": {"streaming": True, "long_response": False},
            "c_dial": {"streaming": True, "long_response": False},
            "c_none": {"streaming": False, "long_response": False},
            "c_rowless": {"streaming": True, "long_response": True},
            "c_bad": None,
            "c_array": None,
            "c_null": None,
        }
        cursor = await db.execute(
            "SELECT COUNT(*) AS n FROM conversations"
            " WHERE composer_prefs LIKE '%\"reasoning\"%'"
        )
        assert (await cursor.fetchone())["n"] == 0

        # --- the rest of the data survived
        cursor = await db.execute("SELECT * FROM user_settings")
        row = await cursor.fetchone()
        # (default_long_response, seeded 1, is gone since 008 — with the toggle)
        assert (row["color_scheme"], row["default_streaming"]) == ("paper", 0)
        assert "default_long_response" not in list(row.keys())
        cursor = await db.execute(
            "SELECT reasoning, reasoning_enabled, reasoning_level FROM messages"
        )
        assert tuple(await cursor.fetchone()) == ("trace", 1, None)

        # --- wizard_runs cascade with the endpoint (no conversation pins e_effort)
        await db.execute("DELETE FROM endpoints WHERE id = 'e_effort'")
        await db.commit()
        assert "gpt" not in await _runs(db)
    finally:
        await db.close()


async def test_migration_006_on_a_fresh_database(tmp_path: Path) -> None:
    """No rows to map: the struct defaults on a bare insert are Always on, and
    a run row can be written and read back for a row-less model."""
    db_file = tmp_path / "t.db"
    await run_migrations(db_file)
    db = await connect(db_file)
    try:
        await db.execute(
            "INSERT INTO endpoints (id, name, base_url, created_at) VALUES ('e', 'n', 'u', 't')"
        )
        await db.execute(
            "INSERT INTO model_settings (id, endpoint_id, model, context_length)"
            " VALUES ('m', 'e', 'mod', 8192)"
        )
        await db.execute(
            "INSERT INTO wizard_runs (endpoint_id, model, report) VALUES ('e', 'rowless', '{}')"
        )
        await db.commit()
        rows = await _settings(db)
        assert _values(rows["mod"]) == reasoning.preset_values("always_on")
        assert rows["mod"]["reasoning_shape"] == "none"
        runs = await _runs(db)
        assert runs["rowless"]["unmeasured"] == "[]" and runs["rowless"]["proposed"] is None
        assert await _prefs(db) == {}
    finally:
        await db.close()
