"""The README's departed-user procedure, run as written: its ``sh`` block
(the ``sqlite3`` calls through a stand-in on PATH, so no CLI is needed)
against a populated two-user database and data directory. Afterwards the
departed uid has no row in any table that references ``users(uid)`` — found
through ``PRAGMA foreign_key_list``, so a new user table can't slip past —
the other user is untouched, the foreign keys check clean, and the departed
user's attachment directory, blobs, previews and attachment copies are gone
from disk while the other user's stay."""

import asyncio
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
from conftest import as_user, png_bytes, seed_model, upload_attachment
from fastapi import FastAPI
from mail_fixtures import app_db, send_note, send_request, take_up
from test_attachments import insert_byteless
from test_files_upload import put_file

from bungalow import attachments, copies, filestore
from bungalow.db import db_path

README = Path(__file__).resolve().parent.parent / "README.md"
GONE, STAYS = "leaver", "stayer"

# `sqlite3 FILE "SQL"`: each statement in autocommit, as the CLI runs them,
# rows printed in its list mode; a failing statement exits non-zero.
SHIM = f"""#!{sys.executable}
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
buffer = ""
for chunk in sys.argv[2].split(";"):
    buffer += chunk + ";"
    if sqlite3.complete_statement(buffer):
        if buffer.strip() != ";":
            for row in conn.execute(buffer):
                print("|".join("" if v is None else str(v) for v in row))
        buffer = ""
"""


def departed_block() -> str:
    text = README.read_text()
    section = text[text.index("**Departed users.**") :]
    match = re.search(r"```sh\n(.*?)```", section, re.DOTALL)
    assert match is not None and "file_blobs" in match.group(1)
    return match.group(1)


def user_tables(db: sqlite3.Connection) -> list[tuple[str, str]]:
    """``(table, column)`` for every column referencing ``users(uid)``."""
    found = [("users", "uid")]
    for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
        for fk in db.execute(f"PRAGMA foreign_key_list({table})"):
            if fk[2] == "users" and fk[4] == "uid":
                found.append((table, fk[3]))
    return found


def counts(db: sqlite3.Connection, uid: str) -> dict[tuple[str, str], int]:
    return {
        (table, column): db.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {column} = ?", (uid,)
        ).fetchone()[0]
        for table, column in user_tables(db)
    }


def messages_of(db: sqlite3.Connection, uid: str) -> int:
    return db.execute(
        "SELECT COUNT(*) FROM messages m JOIN conversations c ON c.id = m.conversation_id"
        " WHERE c.user_uid = ?",
        (uid,),
    ).fetchone()[0]


async def populate(app: FastAPI, client: httpx.AsyncClient, uid: str) -> None:
    """A project with a folder, a file with two versions (the first hidden
    and kept by a byte-less attachment), an image, two project chats with a
    note between them and a question that asked another (its chains and its
    wait), a Simple chat with a sent message and its attachment, a write
    kept as a proposal, an unlinked upload, a prompt, settings, and a
    preview and an attachment copy for every blob."""
    headers = as_user(uid)
    project = (await client.post("/api/projects", json={"name": "P"}, headers=headers)).json()
    folder = (
        await client.post(
            f"/api/projects/{project['id']}/folders", json={"name": "docs"}, headers=headers
        )
    ).json()
    first = await put_file(client, project["id"], b"one " + uid.encode(), "a.txt", uid=uid)
    await put_file(
        client, project["id"], b"two " + uid.encode(), "a.txt", uid=uid, on_conflict="replace"
    )
    await put_file(client, project["id"], png_bytes(), "p.png", uid=uid, folder_id=folder["id"])
    chats = []
    for body in (
        {"endpoint_id": "ep-1", "model": "test-model", "project_id": project["id"]},
        {"endpoint_id": "ep-1", "model": "test-model", "project_id": project["id"]},
        {"endpoint_id": "ep-1", "model": "test-model"},
    ):
        chat = await client.post("/api/conversations", json=body, headers=headers)
        assert chat.status_code == 201, chat.text
        chats.append(chat.json()["id"])
    db = await app_db(app)
    try:
        await send_note(db, chats[0], chats[1], f"for {uid}", uid=uid)
        # A question taken up, which asks another: a chain and a wait.
        asked, _ = await send_request(db, chats[0], chats[1], f"asks {uid}", uid=uid)
        turn, _, planned = await take_up(db, chats[1], [asked.id], uid=uid)
        await send_request(
            db, chats[1], chats[0], "and back", uid=uid, turn=turn, targets=planned.target_ids
        )
    finally:
        await db.close()
    linked = await upload_attachment(client, b"linked " + uid.encode(), uid=uid)
    sent = await client.post(
        f"/api/conversations/{chat.json()['id']}/messages",
        json={"content": "hi", "attachment_ids": [linked["id"]], "stream": False},
        headers=headers,
    )
    assert sent.status_code == 201, sent.text
    await upload_attachment(client, b"unlinked " + uid.encode(), uid=uid)
    prompt = await client.post(
        "/api/prompts", json={"name": "mine", "body": "be brief"}, headers=headers
    )
    assert prompt.status_code == 201, prompt.text
    settings = await client.put(
        "/api/settings",
        json={
            "color_scheme": "paper",
            "font": "system",
            "text_size": "m",
            "default_streaming": True,
        },
        headers=headers,
    )
    assert settings.status_code == 200, settings.text

    data_dir = app.state.settings.data_dir
    version_id = first.json()["entry"]["latest"]["id"]
    db = sqlite3.connect(db_path(data_dir))
    db.execute("UPDATE project_file_versions SET hidden_at = 't' WHERE id = ?", (version_id,))
    db.execute(
        "INSERT INTO file_proposals (message_id, owner_uid, path, reason)"
        " VALUES (?, ?, 'a.txt', 'carried')",
        (sent.json()["assistant_message"]["id"], uid),
    )
    db.commit()
    db.close()
    await insert_byteless(data_dir, version_id, uid=uid)
    db = sqlite3.connect(db_path(data_dir))
    rows = db.execute("SELECT id FROM file_blobs WHERE owner_uid = ?", (uid,)).fetchall()
    blob_ids = [row[0] for row in rows]
    db.close()
    for blob_id in blob_ids:
        preview = filestore.preview_dir(data_dir, blob_id)
        preview.mkdir(parents=True, exist_ok=True)
        (preview / "image-2048.png").write_bytes(b"p")
        copy = copies.copy_dir(data_dir, blob_id)
        copy.mkdir(parents=True, exist_ok=True)
        (copy / "image-2048.png").write_bytes(b"c")


async def test_the_readme_procedure_removes_a_departed_user_and_nothing_else(
    app: FastAPI, client: httpx.AsyncClient, tmp_path: Path
) -> None:
    await seed_model(app)
    for uid in (GONE, STAYS):
        await populate(app, client, uid)
    data_dir = app.state.settings.data_dir
    db = sqlite3.connect(db_path(data_dir))
    before_gone, kept = counts(db, GONE), counts(db, STAYS)
    kept_messages = messages_of(db, STAYS)
    blobs = "SELECT id FROM file_blobs WHERE owner_uid = ?"
    gone_blobs = [row[0] for row in db.execute(blobs, (GONE,))]
    kept_blobs = [row[0] for row in db.execute(blobs, (STAYS,))]
    db.close()
    # The departed user holds a row in every user table, so each delete is exercised.
    assert all(before_gone.values()), before_gone
    assert gone_blobs and kept_blobs and kept_messages

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sqlite3").write_text(SHIM)
    (bin_dir / "sqlite3").chmod(0o755)
    script = (
        departed_block()
        .replace("<uid>", GONE)
        .replace("<dir>", attachments.uid_segment(GONE))
        .replace("/tmp/", f"{tmp_path}/")
    )
    await asyncio.to_thread(
        subprocess.run,
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=data_dir.parent,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        check=True,
        timeout=60,
    )

    db = sqlite3.connect(db_path(data_dir))
    assert set(counts(db, GONE).values()) == {0}
    assert counts(db, STAYS) == kept
    # The waits went with the mail; the other user's stay.
    assert db.execute(
        "SELECT COUNT(*) FROM mail_waits w JOIN mail m ON m.id = w.request_id"
    ).fetchone()[0] == db.execute("SELECT COUNT(*) FROM mail_waits").fetchone()[0] == 1
    assert messages_of(db, STAYS) == kept_messages
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    db.close()
    assert not (data_dir / "attachments" / attachments.uid_segment(GONE)).exists()
    assert (data_dir / "attachments" / attachments.uid_segment(STAYS)).is_dir()
    for blob_id in gone_blobs:
        assert not filestore.blob_path(data_dir, blob_id).exists()
        assert not filestore.preview_dir(data_dir, blob_id).exists()
        assert not copies.copy_dir(data_dir, blob_id).exists()
    for blob_id in kept_blobs:
        assert filestore.blob_path(data_dir, blob_id).is_file()
        assert filestore.preview_dir(data_dir, blob_id).is_dir()
        assert copies.copy_dir(data_dir, blob_id).is_dir()
