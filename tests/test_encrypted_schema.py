import asyncio
import re
import sqlite3
from pathlib import Path

import pytest

from bungalow import crypto, db

SEALED_COLUMNS = {
    "projects": ["name"],
    "conversations": [
        "title",
        "draft",
        "system_prompt",
        "system_prompt_name",
        "summary",
        "forked_from_title",
    ],
    "messages": ["content", "reasoning", "tool_calls", "tool_summary"],
}
KEY = crypto.new_key()


@pytest.fixture
async def conn(tmp_path: Path):
    path = tmp_path / "t.db"
    await db.run_migrations(path)
    c = sqlite3.connect(path)
    c.executescript(
        """
        INSERT INTO users(uid, username, last_seen) VALUES ('u', 'u', 't');
        INSERT INTO endpoints(id, name, base_url, created_at) VALUES ('e', 'e', 'http://x', 't');
        """
    )
    project(c, "enc", encrypted=True)
    project(c, "plain", encrypted=False)
    yield c
    c.close()


def project(c, pid, *, encrypted):
    name = crypto.seal_text(KEY, pid, "name") if encrypted else "name"
    c.execute(
        "INSERT INTO projects(id, owner_uid, name, created_at, updated_at, encrypted)"
        " VALUES (?, 'u', ?, 't', 't', ?)",
        (pid, name, int(encrypted)),
    )


def chat(c, cid, pid, title):
    c.execute(
        "INSERT INTO conversations(id, user_uid, endpoint_id, model, title, created_at,"
        " updated_at, project_id) VALUES (?, 'u', 'e', 'm', ?, 't', 't', ?)",
        (cid, title, pid),
    )


def message(c, mid, cid, content):
    c.execute(
        "INSERT INTO messages(id, conversation_id, role, content, created_at)"
        " VALUES (?, ?, 'user', ?, 't')",
        (mid, cid, content),
    )


def s(pid, text="secret"):
    return crypto.seal_text(KEY, pid, text)


# Since migration 032 a project's name may be plain in an encrypted project;
# a sealed one still has to be its own project's.
PLAIN_ALLOWED = {"projects"}


def test_every_sealed_column_is_guarded_both_ways(conn):
    sql = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"))
    for table in PLAIN_ALLOWED:
        assert f"sealed_{table}_insert_plain" not in sql
        assert f"sealed_{table}_update_plain" not in sql
    for table, columns in SEALED_COLUMNS.items():
        for op in ("insert", "update"):
            for kind in ("plain", "misplaced"):
                if kind == "plain" and table in PLAIN_ALLOWED:
                    continue
                body = sql[f"sealed_{table}_{op}_{kind}"]
                for column in columns:
                    assert re.search(rf"NEW\.{column}\b", body), (table, op, kind, column)
            if op == "update" and table not in PLAIN_ALLOWED:
                head = sql[f"sealed_{table}_update_plain"].split("\n", 1)[0]
                assert all(column in head for column in columns)


def test_encrypted_project_refuses_plaintext(conn):
    conn.execute(
        "INSERT INTO projects(id, owner_uid, name, created_at, updated_at, encrypted)"
        " VALUES ('y', 'u', 'plain name', 't', 't', 1)"
    )
    conn.execute("UPDATE projects SET name = 'renamed' WHERE id = 'enc'")
    with pytest.raises(sqlite3.IntegrityError, match="plaintext_in_encrypted_project"):
        chat(conn, "c1", "enc", "plain title")
    chat(conn, "c1", "enc", s("enc"))
    with pytest.raises(sqlite3.IntegrityError, match="plaintext_in_encrypted_project"):
        message(conn, "m1", "c1", "plain words")
    message(conn, "m1", "c1", s("enc"))
    message(conn, "m2", "c1", "")
    with pytest.raises(sqlite3.IntegrityError, match="plaintext_in_encrypted_project"):
        conn.execute("UPDATE conversations SET draft = 'typed' WHERE id = 'c1'")
    with pytest.raises(sqlite3.IntegrityError, match="plaintext_in_encrypted_project"):
        conn.execute("UPDATE messages SET reasoning = 'thought' WHERE id = 'm1'")
    conn.execute("UPDATE conversations SET draft = NULL WHERE id = 'c1'")


def test_sealed_values_stay_in_their_project(conn):
    with pytest.raises(sqlite3.IntegrityError, match="sealed_value_misplaced"):
        chat(conn, "c2", "plain", s("plain"))
    with pytest.raises(sqlite3.IntegrityError, match="sealed_value_misplaced"):
        chat(conn, "c3", None, s("enc"))
    project(conn, "enc2", encrypted=True)
    with pytest.raises(sqlite3.IntegrityError, match="sealed_value_misplaced"):
        chat(conn, "c4", "enc2", s("enc"))
    project(conn, "en", encrypted=True)
    with pytest.raises(sqlite3.IntegrityError, match="sealed_value_misplaced"):
        chat(conn, "c5", "en", s("enc"))
    chat(conn, "c6", "plain", "fine")
    with pytest.raises(sqlite3.IntegrityError, match="sealed_value_misplaced"):
        message(conn, "m3", "c6", s("enc"))
    with pytest.raises(sqlite3.IntegrityError, match="sealed_value_misplaced"):
        conn.execute("UPDATE projects SET name = ? WHERE id = 'enc'", (s("enc2"),))


def test_other_blobs_and_plain_text_unaffected(conn):
    chat(conn, "c7", "plain", "title")
    message(conn, "m4", "c7", "words")
    chat(conn, "c8", None, "simple chat")
    message(conn, "m5", "c8", "words")


def test_encrypted_flag_is_fixed(conn):
    for pid, value in (("enc", 0), ("plain", 1)):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE projects SET encrypted = ? WHERE id = ?", (value, pid))
    with pytest.raises(sqlite3.IntegrityError, match="encrypted_flag_is_fixed"):
        conn.execute(
            "UPDATE projects SET encrypted = 1, name = ? WHERE id = 'plain'", (s("plain"),)
        )


def test_down_script_refused_while_encrypted_projects_exist(tmp_path: Path):
    from test_migration_fork import (
        DOWN_029,
        DOWN_030,
        DOWN_031,
        DOWN_032,
        DOWN_033,
        cli_script,
        migrate_to,
        schema,
    )

    fresh28 = tmp_path / "fresh28.db"
    migrate_to(fresh28, tmp_path, 28)
    path = tmp_path / "d.db"
    asyncio.run(db.run_migrations(path))
    c = sqlite3.connect(path)
    c.execute("INSERT INTO users(uid, username, last_seen) VALUES ('u', 'u', 't')")
    project(c, "enc", encrypted=True)
    c.execute(
        "INSERT INTO projects(id, owner_uid, name, created_at, updated_at, encrypted)"
        " VALUES ('named', 'u', 'plain name', 't', 't', 1)"
    )
    c.commit()
    for down in (DOWN_032, DOWN_031, DOWN_030, DOWN_029):
        with pytest.raises(sqlite3.IntegrityError):
            c.executescript(cli_script(down))
        c.rollback()
        assert c.execute("PRAGMA user_version").fetchone()[0] == 33
    c.execute("DELETE FROM projects WHERE id = 'named'")
    c.commit()
    c.executescript(cli_script(DOWN_033))
    c.executescript(cli_script(DOWN_032))
    assert c.execute("PRAGMA user_version").fetchone()[0] == 31
    with pytest.raises(sqlite3.IntegrityError, match="plaintext_in_encrypted_project"):
        c.execute("UPDATE projects SET name = 'plain again' WHERE id = 'enc'")
    for down in (DOWN_031, DOWN_030, DOWN_029):
        with pytest.raises(sqlite3.IntegrityError):
            c.executescript(cli_script(down))
        c.rollback()
    c.execute("DELETE FROM projects")
    c.commit()
    c.executescript(cli_script(DOWN_031))
    c.executescript(cli_script(DOWN_030))
    c.executescript(cli_script(DOWN_029))
    assert c.execute("PRAGMA user_version").fetchone()[0] == 28
    c.close()
    assert schema(path) == schema(fresh28)


def test_032_down_returns_schema_31_and_up_again(tmp_path: Path):
    from test_migration_fork import DOWN_032, DOWN_033, cli_script, migrate_to, schema

    fresh31 = tmp_path / "fresh31.db"
    migrate_to(fresh31, tmp_path, 31)
    path = tmp_path / "r.db"
    asyncio.run(db.run_migrations(path))
    after32 = schema(path)
    c = sqlite3.connect(path)
    c.executescript(cli_script(DOWN_033))
    c.executescript(cli_script(DOWN_032))
    c.close()
    assert schema(path) == schema(fresh31)
    asyncio.run(db.run_migrations(path))
    assert schema(path) == after32
    c = sqlite3.connect(path)
    try:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 33
        triggers = c.execute("SELECT count(*) FROM sqlite_master WHERE type = 'trigger'")
        assert triggers.fetchone()[0] == 39
    finally:
        c.close()
