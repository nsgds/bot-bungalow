"""The startup integrity check (M13 step 2, L6-1): ``run_migrations`` runs
``PRAGMA integrity_check`` before migrating and returns ``Integrity``. A
damaged file still starts, still migrates, and is reported in one ERROR line
that carries no row content; the admin settings carry the result."""

import logging
import sqlite3
from pathlib import Path

import pytest
from conftest import as_admin, as_user, make_settings
from fake_openai import FakeOpenAI

from bungalow.db import MIGRATIONS_DIR, Integrity, run_migrations

MARKER = "zq-row-content-never-logged"


def _newest() -> int:
    return max(int(f.name.split("_", 1)[0]) for f in MIGRATIONS_DIR.glob("[0-9]*.sql"))


def _version(db_file: Path) -> int:
    with sqlite3.connect(db_file) as conn:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _damage(db_file: Path) -> None:
    """An index whose entries no longer match its table: the shape of the
    audit's corruption ("wrong # of entries in index", row missing from
    index), which ``quick_check`` does not look for."""
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY, a TEXT, b TEXT)")
        conn.execute("CREATE INDEX probe_a ON probe (a)")
        conn.executemany(
            "INSERT INTO probe (a, b) VALUES (?, ?)",
            [(f"{MARKER}-a{i}", f"{MARKER}-b{i}") for i in range(20)],
        )
        conn.commit()
        conn.execute("PRAGMA writable_schema = ON")
        conn.execute(
            "UPDATE sqlite_master SET sql = 'CREATE INDEX probe_a ON probe (b)'"
            " WHERE name = 'probe_a'"
        )
        conn.commit()
    finally:
        conn.close()


def _errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_an_intact_database_checks_ok_and_logs_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db_file = tmp_path / "bungalow.db"
    await run_migrations(db_file)
    caplog.clear()
    result = await run_migrations(db_file)
    assert isinstance(result, Integrity)
    assert (result.ok, result.problems) == (True, 0)
    assert result.checked_at.endswith("+00:00")
    assert _errors(caplog) == []


async def test_a_damaged_database_is_reported_and_still_migrates(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db_file = tmp_path / "bungalow.db"
    first = tmp_path / "first"
    first.mkdir()
    one = min(MIGRATIONS_DIR.glob("[0-9]*.sql"))
    (first / one.name).write_text(one.read_text())
    await run_migrations(db_file, first)
    _damage(db_file)
    assert _version(db_file) < _newest()  # control: there is migrating left to do

    caplog.clear()
    result = await run_migrations(db_file)

    assert result.ok is False
    assert result.problems >= 1
    assert _version(db_file) == _newest()
    errors = _errors(caplog)
    assert len(errors) == 1
    line = errors[0].getMessage()
    assert "integrity" in line
    assert "probe_a" in line
    assert "-wal" in line and "-shm" in line
    assert MARKER not in caplog.text


async def test_the_app_starts_on_a_damaged_database_and_tells_the_admin(
    tmp_path: Path, fake_openai: FakeOpenAI
) -> None:
    import httpx

    from bungalow.main import create_app

    settings = make_settings(tmp_path / "data")
    db_file = settings.data_dir / "bungalow.db"
    await run_migrations(db_file)
    _damage(db_file)

    app = create_app(settings, transport=fake_openai.transport, automatic=False)
    async with app.router.lifespan_context(app):
        assert app.state.integrity.ok is False
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            listed = await c.get("/api/conversations", headers=as_user("alice"))
            assert listed.status_code == 200
            admin = await c.get("/api/admin/settings", headers=as_admin())
            assert admin.status_code == 200
            integrity = admin.json()["integrity"]
            assert integrity["ok"] is False
            assert integrity["problems"] >= 1
            assert integrity["checked_at"] == app.state.integrity.checked_at
            refused = await c.get("/api/admin/settings", headers=as_user("alice"))
            assert refused.status_code == 403


def test_the_readme_restore_removes_the_wal_and_shm_first() -> None:
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text()
    restore = readme[readme.index("**Backup and restore.**") :]
    steps = restore[: restore.index("Headless:")]
    assert "remove `data/bungalow.db-wal` and\n   `data/bungalow.db-shm`" in steps
    assert steps.index("bungalow.db-shm") < steps.index("restore the database snapshot")
