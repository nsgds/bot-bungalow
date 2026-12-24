"""Migration 033: ``messages.raw_write_excess``, NULL on every row it finds;
its down script returns schema 32 exactly, and up again."""

import asyncio
import sqlite3
from pathlib import Path

from test_migration_fork import DOWN_033, cli_script, migrate_to, schema, seed

from bungalow import db


def test_033_adds_the_column_null_and_its_down_returns_schema_32(tmp_path: Path) -> None:
    fresh32 = tmp_path / "fresh32.db"
    migrate_to(fresh32, tmp_path, 32)
    path = tmp_path / "r.db"
    migrate_to(path, tmp_path, 32)
    c = sqlite3.connect(path)
    seed(c)
    c.execute("UPDATE messages SET role = 'assistant', prompt_tokens = 900")
    c.commit()
    c.close()
    asyncio.run(db.run_migrations(path))
    after = schema(path)
    c = sqlite3.connect(path)
    try:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 33
        assert c.execute("SELECT prompt_tokens, raw_write_excess FROM messages").fetchall() == [
            (900, None)
        ]
        c.executescript(cli_script(DOWN_033))
        assert c.execute("PRAGMA user_version").fetchone()[0] == 32
        assert c.execute("SELECT id, prompt_tokens FROM messages").fetchall() == [("m", 900)]
    finally:
        c.close()
    assert schema(path) == schema(fresh32)
    asyncio.run(db.run_migrations(path))
    assert schema(path) == after
