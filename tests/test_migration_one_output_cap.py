"""Migration 008 (M5.2, one output cap) against a database at user_version 7
with rows of every shape the collapse must handle: the admin's standard cap
stays as chosen, the extended cap joins bounded to a quarter of the window,
the larger wins, the result is bounded to half the window (the new PUT
rule) — clamped, never refused — the extended column and the user-level
toggle default are gone, and ``messages.long_response`` survives with its
values (history, still rendered)."""

import shutil
from pathlib import Path

import aiosqlite

from bungalow.db import MIGRATIONS_DIR, connect, run_migrations

# (model, context_length, max_output_tokens, extended) -> expected cap
ROWS: list[tuple[str, int, int, int, int]] = [
    ("gemma", 262144, 4096, 16384, 16384),  # the quarter (65536) never binds
    ("replay", 131072, 4096, 16384, 16384),  # nor here (32768)
    ("qwen", 32768, 4096, 16384, 8192),  # a 32k window: the extended 16384 is bounded to a quarter
    ("tiny", 4096, 4096, 16384, 2048),  # a legal-at-v7 full-window cap → the half
    ("tinier", 2048, 512, 512, 512),  # a small cap set on purpose stays (no floor here)
    ("odd", 8192, 6000, 2000, 4096),  # the standard cap above the quarter stays, to the half
    ("chosen", 8192, 4096, 4096, 4096),  # a deliberate half-window cap survives intact
    ("small", 8192, 1500, 1500, 1500),  # already inside the bound: untouched
    ("micro", 100, 50, 99, 50),  # a window below 2048: the old rule allowed it, the half holds
    ("edge", 2047, 500, 16384, 511),  # ext → 511 (the quarter) beats 500; 511 <= 1023
]


async def _columns(db: aiosqlite.Connection, table: str) -> list[str]:
    cursor = await db.execute(f"PRAGMA table_info({table})")
    return [row["name"] for row in await cursor.fetchall()]


async def _seed_m4_database(db_file: Path, tmp_path: Path) -> None:
    older = tmp_path / "older"
    older.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("00[1-7]_*.sql")):
        shutil.copy(file, older / file.name)
    await run_migrations(db_file, older)
    db = await connect(db_file)
    try:
        await db.execute(
            "INSERT INTO users (uid, username, is_seen_admin, last_seen) VALUES ('u', 'u', 0, 't')"
        )
        await db.execute(
            "INSERT INTO endpoints (id, name, base_url, created_at)"
            " VALUES ('e', 'E', 'http://x', 't')"
        )
        for model, context_length, cap, extended, _ in ROWS:
            await db.execute(
                "INSERT INTO model_settings (id, endpoint_id, model, enabled, context_length,"
                " max_output_tokens, extended_max_output_tokens) VALUES (?, 'e', ?, 1, ?, ?, ?)",
                (f"ms-{model}", model, context_length, cap, extended),
            )
        await db.execute(
            "INSERT INTO user_settings (uid, color_scheme, default_streaming,"
            " default_long_response, updated_at) VALUES ('u', 'paper', 0, 1, 't')"
        )
        await db.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
            " updated_at) VALUES ('c', 'u', 'e', 'gemma', 'T', 't', 't')"
        )
        for i, (role, flag) in enumerate((("user", 1), ("assistant", 1), ("user", 0))):
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at,"
                " long_response) VALUES (?, 'c', ?, ?, ?, ?)",
                (f"m{i}", role, f"text {i}", f"2026-09-08T00:00:0{i}+00:00", flag),
            )
        await db.commit()
    finally:
        await db.close()


async def test_migration_008_collapses_clamps_and_keeps_history(tmp_path: Path) -> None:
    db_file = tmp_path / "t.db"
    await _seed_m4_database(db_file, tmp_path)
    await run_migrations(db_file)  # 001–007 applied: 008 runs here, then 009

    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA user_version")
        assert int((await cursor.fetchone())[0]) == 25
        assert "extended_max_output_tokens" not in await _columns(db, "model_settings")
        assert "default_long_response" not in await _columns(db, "user_settings")
        assert "long_response" in await _columns(db, "messages")

        cursor = await db.execute("SELECT model, max_output_tokens FROM model_settings")
        caps = {row["model"]: row["max_output_tokens"] for row in await cursor.fetchall()}
        assert caps == {model: expected for model, *_, expected in ROWS}
        # The bound holds for every row — a migrated row passes the PUT rule
        # (the reviewer's case: a 1024 floor would have broken it below 2048).
        for model, context_length, *_ in ROWS:
            assert 0 < caps[model] <= context_length // 2, model

        # 010: a pre-existing row reads the new defaults, never NULL.
        cursor = await db.execute(
            "SELECT color_scheme, default_streaming, font, text_size FROM user_settings"
        )
        assert tuple(await cursor.fetchone()) == ("paper", 0, "system", "m")
        cursor = await db.execute("SELECT id, long_response FROM messages ORDER BY created_at")
        assert [tuple(row) for row in await cursor.fetchall()] == [("m0", 1), ("m1", 1), ("m2", 0)]
    finally:
        await db.close()
