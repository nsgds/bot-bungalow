"""Migration 027 (M18): six conversation columns, messages.copied_from and
the mail_copies table, changing no row; the down script returns schema 26
byte for byte when no fork exists, and with forks keeps them as ordinary
chats with their copied rows (their frozen mail goes, as it says)."""

import asyncio
import shutil
import sqlite3
from pathlib import Path

from conftest import down_script

from bungalow.db import run_migrations

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "bungalow" / "migrations"
DOWN_027 = MIGRATIONS_DIR / "down" / "027_fork.sql"


def migrate_to(db_file: Path, tmp_path: Path, last: int) -> None:
    folder = tmp_path / f"upto{last}"
    folder.mkdir(exist_ok=True)
    for file in sorted(MIGRATIONS_DIR.glob("[0-9]*.sql")):
        if int(file.name[:3]) <= last:
            shutil.copy(file, folder / file.name)
    asyncio.run(run_migrations(db_file, folder))


def schema(db_file: Path) -> dict[str, str]:
    conn = sqlite3.connect(db_file)
    try:
        return dict(
            conn.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name")
        )
    finally:
        conn.close()


def seed(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO users (uid, username, is_seen_admin, last_seen) VALUES ('u','u',0,'t')"
    )
    conn.execute(
        "INSERT INTO endpoints (id, name, base_url, created_at) VALUES ('e', 'E', 'http://x', 't')"
    )
    conn.execute(
        "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
        " updated_at) VALUES ('c', 'u', 'e', 'm', 'T', 't', 't')"
    )
    conn.execute(
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
        " VALUES ('m', 'c', 'user', 'hi', 't', 'm')"
    )


def test_027_adds_the_fork_columns_and_changes_no_row(tmp_path: Path) -> None:
    db_file = tmp_path / "b.db"
    migrate_to(db_file, tmp_path, 26)
    conn = sqlite3.connect(db_file)
    seed(conn)
    conn.commit()
    before = (
        conn.execute("SELECT * FROM conversations").fetchall(),
        conn.execute("SELECT * FROM messages").fetchall(),
    )
    conn.close()
    migrate_to(db_file, tmp_path, 27)
    conn = sqlite3.connect(db_file)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 27
        conversations = conn.execute("SELECT * FROM conversations").fetchall()
        assert [row[:-6] for row in conversations] == before[0]
        assert [row[-6:] for row in conversations] == [(None, None, None, None, 0, 0)]
        messages = conn.execute("SELECT * FROM messages").fetchall()
        assert [row[:-1] for row in messages] == before[1]
        assert [row[-1] for row in messages] == [None]
        assert conn.execute("SELECT COUNT(*) FROM mail_copies").fetchone() == (0,)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_the_down_script_returns_schema_26(tmp_path: Path) -> None:
    fresh26 = tmp_path / "fresh26.db"
    migrate_to(fresh26, tmp_path, 26)
    db_file = tmp_path / "b.db"
    migrate_to(db_file, tmp_path, 27)
    conn = sqlite3.connect(db_file)
    seed(conn)
    conn.commit()
    conn.executescript(down_script(DOWN_027))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 26
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone() == (1,)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
    assert schema(db_file) == schema(fresh26)


def test_the_down_script_keeps_forks_as_ordinary_chats(tmp_path: Path) -> None:
    db_file = tmp_path / "b.db"
    migrate_to(db_file, tmp_path, 27)
    conn = sqlite3.connect(db_file)
    seed(conn)
    conn.execute(
        "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
        " updated_at, forked_from, forked_from_title, forked_at)"
        " VALUES ('f', 'u', 'e', 'm', 'T (fork)', 't', 't', 'c', 'T', 't')"
    )
    conn.execute(
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id,"
        " copied_from) VALUES ('fm', 'f', 'user', 'hi', 't', 'fm', 'm')"
    )
    conn.execute(
        "INSERT INTO mail_copies (id, message_id, position, number, kind, state,"
        " recipient_number, recipient_title, text, created_at)"
        " VALUES ('k', 'fm', 0, 1, 'note', 'read', 2, 'T', 'words', 't')"
    )
    conn.commit()
    conn.executescript(down_script(DOWN_027))
    try:
        assert conn.execute("SELECT id FROM conversations ORDER BY id").fetchall() == [
            ("c",),
            ("f",),
        ]
        assert conn.execute("SELECT content FROM messages WHERE id = 'fm'").fetchone() == ("hi",)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "mail_copies" not in tables
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_the_runner_never_applies_the_down_script() -> None:
    assert DOWN_027.exists()
    assert DOWN_027 not in set(MIGRATIONS_DIR.glob("[0-9]*.sql"))


DOWN_028 = MIGRATIONS_DIR / "down" / "028_copied_model.sql"
DOWN_029 = DOWN_028.with_name("029_encrypted_projects.sql")
DOWN_030 = DOWN_028.with_name("030_encrypted_files.sql")
DOWN_031 = DOWN_028.with_name("031_encrypted_mail.sql")
DOWN_032 = DOWN_028.with_name("032_plain_project_names.sql")
DOWN_033 = DOWN_028.with_name("033_raw_write_excess.sql")


def cli_script(path: Path) -> str:
    """A down script as the sqlite3 CLI runs it, minus its dot-commands."""
    return "\n".join(line for line in path.read_text().splitlines() if not line.startswith("."))


def test_028_adds_copied_model_and_its_down_script_returns_schema_27(tmp_path: Path) -> None:
    fresh27 = tmp_path / "fresh27.db"
    migrate_to(fresh27, tmp_path, 27)
    db_file = tmp_path / "b.db"
    migrate_to(db_file, tmp_path, 27)
    conn = sqlite3.connect(db_file)
    seed(conn)
    conn.commit()
    before = conn.execute("SELECT * FROM messages").fetchall()
    conn.close()
    asyncio.run(run_migrations(db_file))
    conn = sqlite3.connect(db_file)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 33
        after = conn.execute("SELECT * FROM messages").fetchall()
        # copied_model (028), then raw_write_excess (033).
        assert [row[:-2] for row in after] == before
        assert [row[-2:] for row in after] == [(None, None)]
        conn.executescript(cli_script(DOWN_033))
        conn.executescript(cli_script(DOWN_032))
        conn.executescript(cli_script(DOWN_031))
        conn.executescript(cli_script(DOWN_030))
        conn.executescript(cli_script(DOWN_029))
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 28
        conn.executescript(down_script(DOWN_028))
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 27
        assert conn.execute("SELECT * FROM messages").fetchall() == before
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
    assert schema(db_file) == schema(fresh27)


def test_028_labels_replies_copied_before_it_from_the_origin_chat(tmp_path: Path) -> None:
    db_file = tmp_path / "b.db"
    migrate_to(db_file, tmp_path, 27)
    conn = sqlite3.connect(db_file)
    seed(conn)
    for chat, model in (("f", "n"), ("g", "p")):
        conn.execute(
            "INSERT INTO conversations (id, user_uid, endpoint_id, model, title, created_at,"
            " updated_at) VALUES (?, 'u', 'e', ?, 'T', 't', 't')",
            (chat, model),
        )
    rows = [
        ("a", "c", "assistant", None),
        ("fm", "f", "user", "m"),
        ("fa", "f", "assistant", "a"),
        ("fz", "f", "assistant", None),
        ("gm", "g", "user", "m"),
        ("ga", "g", "assistant", "a"),
        ("gx", "g", "assistant", "gone"),
    ]
    for row_id, chat, role, copied_from in rows:
        conn.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id,"
            " copied_from) VALUES (?, ?, ?, 'x', 't', 'm', ?)",
            (row_id, chat, role, copied_from),
        )
    conn.commit()
    conn.close()
    asyncio.run(run_migrations(db_file))
    conn = sqlite3.connect(db_file)
    try:
        labels = dict(conn.execute("SELECT id, copied_model FROM messages").fetchall())
    finally:
        conn.close()
    assert labels == {
        "m": None,
        "a": None,
        "fm": None,
        "fa": "m",
        "fz": None,
        "gm": None,
        "ga": "m",
        "gx": None,
    }
