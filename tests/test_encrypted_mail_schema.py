"""Migration 031: mail, chains and fork copies of an encrypted project hold
only sealed values in their text and title columns, a plain project's none."""

# ruff: noqa: F401, F811 (c: the shared schema fixture)
import sqlite3
import subprocess
from pathlib import Path

from test_encrypted_files_schema import DOWN_031, DOWN_032, DOWN_033, c, refused, s

PLAIN = "plain"


def mail(c, mid, pid, text, sender_title=None, recipient_title=None):
    pid_title = (
        recipient_title if recipient_title is not None else (s(pid) if pid != PLAIN else "t")
    )
    c.execute(
        "INSERT INTO mail(id, project_id, owner_uid, number, kind, state, sender_title,"
        " recipient_number, recipient_title, text, created_at)"
        " VALUES (?, ?, 'u', ?, 'note', 'queued', ?, 1, ?, ?, 't')",
        (mid, pid, abs(hash(mid)) % 100000, sender_title, pid_title, text),
    )


def chain(c, cid, pid, first_words):
    c.execute(
        "INSERT INTO mail_chains(id, project_id, owner_uid, first_words, created_at)"
        " VALUES (?, ?, 'u', ?, 't')",
        (cid, pid, first_words),
    )


def copy(c, kid, message_id, text, title):
    c.execute(
        "INSERT INTO mail_copies(id, message_id, position, number, kind, state,"
        " recipient_number, recipient_title, text, created_at)"
        " VALUES (?, ?, 0, 1, 'note', 'read', 1, ?, ?, 't')",
        (kid, message_id, title, text),
    )


def test_mail(c):
    mail(c, "m1", "enc", s("enc"), sender_title=s("enc"))
    mail(c, "m2", PLAIN, "hello", sender_title="Planner")
    refused("plaintext_in_encrypted_project", lambda: mail(c, "m3", "enc", "hello"))
    refused(
        "plaintext_in_encrypted_project",
        lambda: mail(c, "m4", "enc", s("enc"), sender_title="Planner"),
    )
    refused(
        "plaintext_in_encrypted_project",
        lambda: mail(c, "m5", "enc", s("enc"), recipient_title="Researcher"),
    )
    refused("sealed_value_misplaced", lambda: mail(c, "m6", PLAIN, s("enc")))
    refused("sealed_value_misplaced", lambda: mail(c, "m7", "enc", s("enc2")))
    refused(
        "plaintext_in_encrypted_project",
        lambda: c.execute("UPDATE mail SET text = 'x' WHERE id = 'm1'"),
    )
    refused(
        "sealed_value_misplaced",
        lambda: c.execute("UPDATE mail SET project_id = 'enc2' WHERE id = 'm1'"),
    )
    refused(
        "sealed_value_misplaced",
        lambda: c.execute("UPDATE mail SET text = ? WHERE id = 'm2'", (s("enc"),)),
    )
    mail(c, "m8", "enc", s("enc"), recipient_title="")
    c.execute("UPDATE mail SET state = 'read' WHERE id = 'm1'")


def test_chains(c):
    chain(c, "c1", "enc", s("enc"))
    chain(c, "c2", PLAIN, "ask them")
    refused("plaintext_in_encrypted_project", lambda: chain(c, "c3", "enc", "ask them"))
    refused("sealed_value_misplaced", lambda: chain(c, "c4", PLAIN, s("enc")))
    refused(
        "plaintext_in_encrypted_project",
        lambda: c.execute("UPDATE mail_chains SET first_words = 'x' WHERE id = 'c1'"),
    )
    c.execute("UPDATE mail_chains SET paused = 'key', used = 1 WHERE id = 'c1'")


def test_fork_copies_take_the_project_of_their_message(c):
    copy(c, "k1", "mce", s("enc"), s("enc"))
    copy(c, "k2", "mcp", "hi", "Planner")
    copy(c, "k3", "mcs", "hi", "Planner")
    refused("plaintext_in_encrypted_project", lambda: copy(c, "k4", "mce", "hi", s("enc")))
    refused("plaintext_in_encrypted_project", lambda: copy(c, "k5", "mce", s("enc"), "P"))
    refused("sealed_value_misplaced", lambda: copy(c, "k6", "mcp", s("enc"), "Planner"))
    refused("sealed_value_misplaced", lambda: copy(c, "k7", "mcs", "hi", s("enc")))
    refused(
        "sealed_value_misplaced",
        lambda: c.execute("UPDATE mail_copies SET message_id = 'mcp' WHERE id = 'k1'"),
    )


def test_down_031_drops_its_triggers(c):
    path = Path(c.execute("PRAGMA database_list").fetchone()[2])
    c.execute("DELETE FROM messages")
    c.execute("DELETE FROM conversations")
    c.execute("DELETE FROM projects WHERE encrypted = 1")
    c.commit()
    for down in (DOWN_033, DOWN_032, DOWN_031):
        run = subprocess.run(
            ["sqlite3", str(path)],
            input=down.read_text(),
            text=True,
            capture_output=True,
            check=False,
        )
        assert run.returncode == 0, run.stderr
    fresh = sqlite3.connect(path)
    assert fresh.execute("PRAGMA user_version").fetchone()[0] == 30
    assert not fresh.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'sealed_mail%'"
    ).fetchall()
    fresh.close()
