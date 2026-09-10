"""The migration runner's failure contract (M3 audit fix set, lower-severity):
a file whose trailing statement never completes — an unterminated literal, a
trigger body without END — must fail the migration, naming the file, with
``user_version`` untouched, instead of silently dropping the statement and
recording the file as applied (which could never be re-run). Trailing
comments and a last statement without its ``;`` stay fine."""

from pathlib import Path

import pytest

from bungalow.db import connect, run_migrations


async def _state(db_file: Path) -> tuple[int, set[str]]:
    db = await connect(db_file)
    try:
        cursor = await db.execute("PRAGMA user_version")
        version = int((await cursor.fetchone())[0])
        cursor = await db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        return version, {row["name"] for row in await cursor.fetchall()}
    finally:
        await db.close()


async def test_incomplete_trailing_statement_fails_the_file_and_keeps_the_version(
    tmp_path: Path,
) -> None:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_one.sql").write_text("CREATE TABLE one (x TEXT);\n")
    (migrations / "002_two.sql").write_text(
        "CREATE TABLE two (x TEXT);\nINSERT INTO two VALUES ('unterminated;\n"
    )
    db_file = tmp_path / "t.db"
    with pytest.raises(RuntimeError, match="002_two.sql"):
        await run_migrations(db_file, migrations)
    version, tables = await _state(db_file)
    assert version == 1  # 002 is NOT recorded as applied
    assert "one" in tables and "two" not in tables  # its whole transaction rolled back

    # The point of not bumping: fix the file and the same runner applies it.
    (migrations / "002_two.sql").write_text(
        "CREATE TABLE two (x TEXT);\nINSERT INTO two VALUES ('terminated');\n"
    )
    await run_migrations(db_file, migrations)
    version, tables = await _state(db_file)
    assert version == 2 and "two" in tables


async def test_unclosed_trigger_body_is_incomplete_too(tmp_path: Path) -> None:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_one.sql").write_text(
        "CREATE TABLE one (x TEXT);\n"
        "CREATE TRIGGER t AFTER INSERT ON one BEGIN SELECT 1;\n"  # no END
    )
    with pytest.raises(RuntimeError, match="001_one.sql"):
        await run_migrations(tmp_path / "t.db", migrations)
    assert (await _state(tmp_path / "t.db"))[0] == 0


async def test_trailing_comment_and_missing_final_semicolon_still_apply(tmp_path: Path) -> None:
    """Controls for the rule above: neither is an incomplete statement."""
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_one.sql").write_text("CREATE TABLE one (x TEXT);\n-- a trailing note\n")
    (migrations / "002_two.sql").write_text("CREATE TABLE two (x TEXT)\n")
    (migrations / "003_three.sql").write_text("CREATE TABLE three (x TEXT);\n/* block */\n")
    await run_migrations(tmp_path / "t.db", migrations)
    version, tables = await _state(tmp_path / "t.db")
    assert version == 3 and {"one", "two", "three"} <= tables
