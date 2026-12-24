import asyncio
import sqlite3
import subprocess
from pathlib import Path

import pytest

from bungalow import crypto, db

KEY = crypto.new_key()
DOWN = Path(__file__).parent.parent / "bungalow" / "migrations" / "down" / "030_encrypted_files.sql"
DOWN_031 = DOWN.with_name("031_encrypted_mail.sql")
DOWN_032 = DOWN.with_name("032_plain_project_names.sql")
DOWN_033 = DOWN.with_name("033_raw_write_excess.sql")
HMAC_KEY = "\x01" + "ab" * 32


def s(pid: str, text: str = "secret") -> bytes:
    return crypto.seal_text(KEY, pid, text)


@pytest.fixture
def c(tmp_path: Path):
    path = tmp_path / "t.db"
    asyncio.run(db.run_migrations(path))
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        INSERT INTO users(uid, username, last_seen) VALUES ('u', 'u', 't');
        INSERT INTO endpoints(id, name, base_url, created_at) VALUES ('e', 'e', 'http://x', 't');
        """
    )
    for pid, encrypted in (("enc", 1), ("enc2", 1), ("plain", 0)):
        name = s(pid, "n") if encrypted else "n"
        conn.execute(
            "INSERT INTO projects(id, owner_uid, name, created_at, updated_at, encrypted)"
            " VALUES (?, 'u', ?, 't', 't', ?)",
            (pid, name, encrypted),
        )
    for cid, pid in (("ce", "enc"), ("cp", "plain"), ("cs", None)):
        title = s(pid) if pid == "enc" else "t"
        conn.execute(
            "INSERT INTO conversations(id, user_uid, endpoint_id, model, title, created_at,"
            " updated_at, project_id) VALUES (?, 'u', 'e', 'm', ?, 't', 't', ?)",
            (cid, title, pid),
        )
        content = s(pid) if pid == "enc" else "hi"
        conn.execute(
            "INSERT INTO messages(id, conversation_id, role, content, created_at)"
            " VALUES (?, ?, 'assistant', ?, 't')",
            ("m" + cid, cid, content),
        )
    yield conn
    conn.close()


def entry(c, eid, pid, name, key, created_name=None):
    c.execute(
        "INSERT INTO project_entries(id, project_id, owner_uid, kind, name, name_key, created_at,"
        " updated_at, created_name) VALUES (?, ?, 'u', 'file', ?, ?, 't', 't', ?)",
        (eid, pid, name, key, created_name),
    )


def refused(error: str, fn):
    with pytest.raises(sqlite3.IntegrityError, match=error):
        fn()


def test_schema_is_31(c):
    assert c.execute("PRAGMA user_version").fetchone()[0] == 33


def test_entries(c):
    entry(c, "e1", "enc", s("enc"), HMAC_KEY)
    entry(c, "p1", "plain", "a.txt", "a.txt")
    refused("plaintext_in_encrypted_project", lambda: entry(c, "e2", "enc", "a.txt", HMAC_KEY))
    refused("plaintext_in_encrypted_project", lambda: entry(c, "e3", "enc", s("enc"), "a.txt"))
    refused(
        "plaintext_in_encrypted_project",
        lambda: entry(c, "e4", "enc", s("enc"), HMAC_KEY, created_name="a.txt"),
    )
    refused("sealed_value_misplaced", lambda: entry(c, "e5", "enc", s("enc2"), HMAC_KEY))
    refused("sealed_value_misplaced", lambda: entry(c, "p2", "plain", s("plain"), "b"))
    refused("sealed_value_misplaced", lambda: entry(c, "p3", "plain", "b", HMAC_KEY))
    refused(
        "plaintext_in_encrypted_project",
        lambda: c.execute("UPDATE project_entries SET name = 'x' WHERE id = 'e1'"),
    )
    refused(
        "plaintext_in_encrypted_project",
        lambda: c.execute("UPDATE project_entries SET name_key = 'x' WHERE id = 'e1'"),
    )
    refused(
        "sealed_value_misplaced",
        lambda: c.execute("UPDATE project_entries SET project_id = 'plain' WHERE id = 'e1'"),
    )


def proposal(c, mid, path):
    c.execute(
        "INSERT INTO file_proposals(message_id, owner_uid, path, reason)"
        " VALUES (?, 'u', ?, 'carried')",
        (mid, path),
    )


def test_proposals(c):
    proposal(c, "mce", s("enc"))
    proposal(c, "mcp", "notes/a.txt")
    refused(
        "plaintext_in_encrypted_project",
        lambda: c.execute("UPDATE file_proposals SET path = 'x' WHERE message_id = 'mce'"),
    )
    c.execute("DELETE FROM file_proposals")
    refused("plaintext_in_encrypted_project", lambda: proposal(c, "mce", "a.txt"))
    refused("sealed_value_misplaced", lambda: proposal(c, "mcp", s("plain")))
    refused("sealed_value_misplaced", lambda: proposal(c, "mce", s("enc2")))


def attachment(c, aid, filename, sealed_for=None, message_id=None):
    c.execute(
        "INSERT INTO attachments(id, message_id, user_uid, kind, filename, mime, size,"
        " stored_path, token_estimate, created_at, sealed_for)"
        " VALUES (?, ?, 'u', 'text', ?, 'text/plain', 1, 'x', 1, 't', ?)",
        (aid, message_id, filename, sealed_for),
    )


def test_attachments_names_and_claims(c):
    attachment(c, "a1", s("enc"), sealed_for="enc")
    c.execute("UPDATE attachments SET message_id = 'mce' WHERE id = 'a1'")
    attachment(c, "a2", "plain.txt")
    c.execute("UPDATE attachments SET message_id = 'mcp' WHERE id = 'a2'")
    attachment(c, "a3", "simple.txt", message_id="mcs")
    refused(
        "plaintext_in_encrypted_project", lambda: attachment(c, "b1", "x.txt", sealed_for="enc")
    )
    refused("sealed_value_misplaced", lambda: attachment(c, "b2", s("enc")))
    refused("sealed_value_misplaced", lambda: attachment(c, "b3", s("enc2"), sealed_for="enc"))
    refused("attachment_project_mismatch", lambda: attachment(c, "b4", "x.txt", sealed_for="plain"))
    attachment(c, "a4", "loose.txt")
    refused(
        "plaintext_in_encrypted_project|attachment_project_mismatch",
        lambda: c.execute("UPDATE attachments SET message_id = 'mce' WHERE id = 'a4'"),
    )
    attachment(c, "a5", s("enc"), sealed_for="enc")
    refused(
        "attachment_project_mismatch|sealed_value_misplaced",
        lambda: c.execute("UPDATE attachments SET message_id = 'mcp' WHERE id = 'a5'"),
    )
    refused(
        "attachment_project_mismatch|sealed_value_misplaced",
        lambda: c.execute("UPDATE attachments SET message_id = 'mcs' WHERE id = 'a5'"),
    )


def blob(c, bid, sha):
    c.execute(
        "INSERT INTO file_blobs(id, owner_uid, sha256, size, created_at)"
        " VALUES (?, 'u', ?, 1, 't')",
        (bid, sha),
    )


def version(c, vid, pid, eid, bid):
    c.execute(
        "INSERT INTO project_file_versions(id, project_id, owner_uid, entry_id, number, blob_id,"
        " size, action, reader, created_at)"
        " VALUES (?, ?, 'u', ?, 1, ?, 1, 'uploaded', 'text', 't')",
        (vid, pid, eid, bid),
    )


def test_versions_only_use_their_kind_of_blob(c):
    entry(c, "e1", "enc", s("enc"), HMAC_KEY)
    entry(c, "p1", "plain", "a.txt", "a.txt")
    blob(c, "bh", HMAC_KEY)
    blob(c, "bp", "ab" * 32)
    version(c, "ve", "enc", "e1", "bh")
    version(c, "vp", "plain", "p1", "bp")
    refused("blob_project_mismatch", lambda: version(c, "x1", "enc", "e1", "bp"))
    refused("blob_project_mismatch", lambda: version(c, "x2", "plain", "p1", "bh"))
    refused(
        "blob_project_mismatch",
        lambda: c.execute("UPDATE project_file_versions SET blob_id = 'bp' WHERE id = 've'"),
    )


def test_version_attachment_claim(c):
    entry(c, "e1", "enc", s("enc"), HMAC_KEY)
    blob(c, "bh", HMAC_KEY)
    version(c, "ve", "enc", "e1", "bh")

    def attach(aid, sealed_for):
        c.execute(
            "INSERT INTO attachments(id, user_uid, kind, filename, mime, size, version_id,"
            " token_estimate, created_at, sealed_for)"
            " VALUES (?, 'u', 'text', ?, 'text/plain', 1, 've', 1, 't', ?)",
            (aid, s("enc"), sealed_for),
        )

    attach("v1", "enc")
    refused("attachment_project_mismatch|sealed_value_misplaced", lambda: attach("v2", None))


def test_down_refuses_then_restores_29(c, tmp_path):
    path = Path(c.execute("PRAGMA database_list").fetchone()[2])
    c.commit()
    for down in (DOWN_031, DOWN):
        run = subprocess.run(
            ["sqlite3", str(path)],
            input=down.read_text(),
            text=True,
            capture_output=True,
            check=False,
        )
        assert run.returncode != 0
        assert c.execute("PRAGMA user_version").fetchone()[0] == 33
    c.execute("DELETE FROM messages")
    c.execute("DELETE FROM conversations")
    c.execute("DELETE FROM projects WHERE encrypted = 1")
    c.commit()
    for down in (DOWN_033, DOWN_032, DOWN_031, DOWN):
        run = subprocess.run(
            ["sqlite3", str(path)],
            input=down.read_text(),
            text=True,
            capture_output=True,
            check=False,
        )
        assert run.returncode == 0, run.stderr
    fresh = sqlite3.connect(path)
    assert fresh.execute("PRAGMA user_version").fetchone()[0] == 29
    assert "sealed_for" not in [r[1] for r in fresh.execute("PRAGMA table_info(attachments)")]
    assert not fresh.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger'"
        " AND (name LIKE 'sealed_project_entries%'"
        " OR name LIKE 'attachments_project%' OR name LIKE 'versions_blob%')"
    ).fetchall()
