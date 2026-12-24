"""The operator's commands (``python -m bungalow.maintenance``), the startup
checks of where the data lives and who can reach the app, and settings that
are not numbers."""

import sqlite3
from pathlib import Path

import pytest
from conftest import as_admin, as_user, down_script, make_settings
from test_auth import client_for

from bungalow import config, limits, maintenance
from bungalow.config import load_settings
from bungalow.db import db_path, run_migrations

MIB = 1024 * 1024


@pytest.fixture
async def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "data"
    home.mkdir()
    monkeypatch.setenv("BUNGALOW_DATA_DIR", str(home))
    await run_migrations(db_path(home))
    return home


async def test_a_backup_is_whole_and_never_overwrites(
    data: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    held = sqlite3.connect(db_path(data))
    held.execute("INSERT INTO users (uid, username, last_seen) VALUES ('a', 'A', 't')")
    held.commit()  # in the WAL: a bare file copy would miss it
    target = data / "copy.db"
    assert maintenance.main(["backup", str(target)]) == 0
    assert "integrity ok" in capsys.readouterr().out
    with sqlite3.connect(target) as copy:
        assert copy.execute("SELECT username FROM users").fetchall() == [("A",)]
    before = target.read_bytes()
    assert maintenance.main(["backup", str(target)]) == 1
    assert "exists already" in capsys.readouterr().err and target.read_bytes() == before
    assert maintenance.main(["backup", str(data / "none" / "x.db")]) == 1
    held.close()


async def test_no_database_is_an_error_and_makes_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BUNGALOW_DATA_DIR", str(tmp_path / "typo"))
    for command in (["backup", str(tmp_path / "x.db")], ["encrypted-projects", "all"]):
        assert maintenance.main(command) == 1
        assert "no database" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


async def test_who_may_create_encrypted_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = make_settings(tmp_path / "data")
    monkeypatch.setenv("BUNGALOW_DATA_DIR", str(settings.data_dir))

    async def may(uid: str) -> bool:
        return (await client.get("/api/me", headers=as_user(uid))).json()["may_encrypt"]

    async with client_for(settings) as client:
        for command, shown, alice, bob in (
            ([], "no one", False, False),
            (["only", "alice", "carol"], "only alice, carol", True, False),
            (["all"], "everyone", True, True),
            (["off"], "no one", False, False),
        ):
            assert maintenance.main(["encrypted-projects", *command]) == 0
            assert shown in capsys.readouterr().out
            assert (await may("alice"), await may("bob")) == (alice, bob)
    for wrong in (["only"], ["all", "alice"], ["only", " "]):
        with pytest.raises(SystemExit):
            maintenance.main(["encrypted-projects", *wrong])


@pytest.mark.parametrize(
    ("disk_gb", "floor_mb"), [(4, 512), (8, 819), (40, 4096), (200, 20480), (3600, 20480)]
)
async def test_the_free_disk_floor_fits_the_disk_until_it_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disk_gb: int, floor_mb: int
) -> None:
    class Usage:
        total = disk_gb * 1024 * MIB

    monkeypatch.setattr(limits.shutil, "disk_usage", lambda _: Usage)
    unset = make_settings(tmp_path, min_free_disk_mb=None)
    assert limits.default_of(unset, "min_free_disk_mb") == floor_mb
    given = make_settings(tmp_path, min_free_disk_mb=700)
    assert limits.default_of(given, "min_free_disk_mb") == 700


def test_the_floor_is_unset_by_default_and_read_when_given() -> None:
    assert load_settings({}).min_free_disk_mb is None
    assert load_settings({"BUNGALOW_MIN_FREE_DISK_MB": ""}).min_free_disk_mb is None
    assert load_settings({"BUNGALOW_MIN_FREE_DISK_MB": "900"}).min_free_disk_mb == 900


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("BUNGALOW_HOP_BUDGET", "ten"),
        ("BUNGALOW_MAX_BODY_KB", "0"),
        ("BUNGALOW_MAX_IMAGE_DIM", "0"),
        ("BUNGALOW_UPSTREAM_TIMEOUT_S", "nan"),
        ("BUNGALOW_UPSTREAM_TIMEOUT_S", "inf"),
        ("BUNGALOW_MAX_UPLOAD_MB", "-1"),
    ],
)
def test_a_bad_number_is_refused_by_name(name: str, value: str) -> None:
    with pytest.raises(ValueError, match=name):
        load_settings({name: value})


def test_the_admin_group_is_stripped() -> None:
    assert load_settings({"BUNGALOW_ADMIN_GROUP": " staff\n"}).admin_group == "staff"
    assert load_settings({"BUNGALOW_ADMIN_GROUP": ""}).admin_group == ""


@pytest.mark.parametrize(
    ("contained", "mounted", "outside"),
    [(True, "/", True), (True, "data", False), (True, "above", False), (False, "/", False)],
)
async def test_data_in_the_containers_own_layer_is_said_loudly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    contained: bool,
    mounted: str,
    outside: bool,
) -> None:
    home = tmp_path / "data"
    points = {"/": Path("/"), "data": home, "above": tmp_path}
    real = Path.exists
    monkeypatch.setattr(
        Path, "exists", lambda p, **k: contained if str(p) == "/.dockerenv" else real(p, **k)
    )
    monkeypatch.setattr(config.os.path, "ismount", lambda p: Path(p) == points[mounted])
    assert config.outside_volume(home) is outside
    async with client_for(make_settings(home)) as client:
        shown = (await client.get("/api/admin/settings", headers=as_admin())).json()
    assert shown["outside_volume"] is outside
    assert ("is not on a volume" in caplog.text) is outside


@pytest.mark.parametrize(
    ("overrides", "warned"),
    [({}, True), ({"proxy_secret": "s"}, False), ({"allowed_hosts": ("h",)}, False)]
    + [({"single_user": "me"}, False)],
)
async def test_a_header_mode_app_nothing_guards_is_warned_about(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, overrides: dict[str, object], warned: bool
) -> None:
    async with client_for(make_settings(tmp_path, **overrides)):
        pass
    assert ("nor BUNGALOW_ALLOWED_HOSTS is set" in caplog.text) is warned


DOWN = Path(__file__).parent.parent / "bungalow" / "migrations" / "down"


@pytest.mark.parametrize("script", sorted(DOWN.glob("*.sql")), ids=lambda p: p.name[:3])
def test_a_down_script_run_on_another_schema_changes_nothing(script: Path, tmp_path: Path) -> None:
    number = int(script.name[:3])
    statements = down_script(script)
    assert ".bail on" in script.read_text()
    for version in (number - 1, number + 1, 12):
        conn = sqlite3.connect(tmp_path / f"{version}.db", isolation_level=None)
        conn.execute(f"PRAGMA user_version = {version}")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.executescript(statements)
        conn.rollback()
        assert conn.execute("PRAGMA user_version").fetchone() == (version,)
        assert conn.execute("SELECT count(*) FROM sqlite_master").fetchone() == (0,)
        conn.close()
