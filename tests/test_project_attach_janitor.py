"""The janitor and the Disk page around project-file attachments: unsent
rows swept in short transactions, a hidden version released with its last
staged rows and its copies after the commit, the people's figures blind to
version rows and copies, and a delete's preview figure that leaves copies
out."""

from typing import Any

import aiosqlite
import httpx
from conftest import png_bytes
from fastapi import FastAPI
from pdf_fixtures import simple_pdf
from test_attachment_send import send
from test_attachments import wait_until
from test_files_upload import execute, new_project, query
from test_project_attach import VISION, attach, blob_of, chat, seed, upload

from bungalow import attachments, copies, deletion, disk, filestore
from bungalow.db import connect, db_path

OLD = "2026-01-01T00:00:00.000000+00:00"


async def sweep_conn(app: FastAPI) -> aiosqlite.Connection:
    await wait_until(lambda: app.state.store_janitor["swept_at"] is not None)
    return await connect(db_path(app.state.settings.data_dir))


async def test_unsent_rows_are_swept_in_batches(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"w", "w.txt")
    rows = [
        (filestore.new_id(), OLD, entry["latest"]["id"])
        for _ in range(10 * attachments.ORPHAN_BATCH)
    ]
    conn = await sweep_conn(app)
    try:
        await conn.executemany(
            "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
            " stored_path, token_estimate, created_at, version_id)"
            " VALUES (?, NULL, 'alice', 'text', 'w.txt', 'text/plain', 1, NULL, 1, ?, ?)",
            rows,
        )
        await conn.commit()
        batches: list[int] = []
        deletes = 0
        real_execute, real_commit = conn.execute, conn.commit

        def counting(sql: str, *args: Any) -> Any:
            nonlocal deletes
            if sql.startswith("DELETE FROM attachments"):
                deletes += 1
            return real_execute(sql, *args)

        async def committing() -> None:
            nonlocal deletes
            batches.append(deletes)
            deletes = 0
            await real_commit()

        conn.execute = counting
        conn.commit = committing
        result = await attachments.sweep_orphans(conn, app.state.settings.data_dir)
    finally:
        await conn.close()
    assert result == {"count": len(rows), "bytes": 0}
    assert len(batches) >= 10 and max(batches) <= attachments.ORPHAN_BATCH
    assert sum(batches) == len(rows)
    assert await query(app, "SELECT COUNT(*) FROM attachments") == [(0,)]


async def test_a_hidden_versions_last_staged_set_takes_its_copies_along(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    entry = await upload(client, project_id, simple_pdf(2), "d.pdf")
    await upload(client, project_id, simple_pdf(3), "d.pdf", on_conflict="replace")
    old = entry["latest"]["id"]
    response = await attach(client, project_id, entry, VISION, version_id=old)
    assert response.status_code == 201, response.text
    blob_id = await blob_of(app, old)
    assert copies.complete_set(data_dir, blob_id, 2048, 2)
    await execute(app, "UPDATE project_file_versions SET hidden_at = 't' WHERE id = ?", old)
    await execute(app, "UPDATE attachments SET created_at = ?", OLD)
    conn = await sweep_conn(app)
    try:
        result = await attachments.sweep_orphans(conn, data_dir)
    finally:
        await conn.close()
    assert result == {"count": 3, "bytes": 0}
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions WHERE id = ?", old) == [
        (0,)
    ]
    assert not filestore.blob_path(data_dir, blob_id).exists()
    assert not copies.copy_dir(data_dir, blob_id).exists()


async def test_the_peoples_figures_ignore_version_rows_and_copies(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    picture = await upload(client, project_id, png_bytes((300, 300)), "p.png")
    text = await upload(client, project_id, b"some words", "t.txt")
    conversation_id = await chat(client, project_id)
    ids = []
    for entry in (picture, text):
        response = await attach(client, project_id, entry, {"conversation_id": conversation_id})
        ids.append(response.json()["id"])
    assert (await send(client, conversation_id, "x", ids)).status_code == 201
    await attach(client, project_id, text, VISION)
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        people, _ = await disk.people(conn)
        freed = await disk.freed_bytes(conn, "project", ["alice"], "9999-01-01T00:00:00+00:00")
    finally:
        await conn.close()
    blobs = picture["size"] + text["size"]
    assert people == [
        {"uid": "alice", "username": "alice", "simple_bytes": 0, "project_bytes": blobs}
    ]
    assert freed == blobs


async def test_a_deletes_preview_figure_leaves_copies_out(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    data_dir = app.state.settings.data_dir
    project_id = await new_project(client)
    picture = await upload(client, project_id, png_bytes((200, 100)), "p.png")
    assert (await attach(client, project_id, picture, VISION)).status_code == 201
    blob_id = await blob_of(app, picture["latest"]["id"])
    preview = filestore.preview_dir(data_dir, blob_id)
    preview.mkdir(parents=True)
    (preview / "image-2048.png").write_bytes(b"v" * 11)
    assert copies.copy_dir(data_dir, blob_id).exists()
    conn = await connect(db_path(data_dir))
    try:
        await conn.execute("BEGIN IMMEDIATE")
        result = await deletion.delete_project_rows(conn, "alice", project_id)
        await conn.commit()
    finally:
        await conn.close()
    freed, previews = deletion.unlink_deleted(data_dir, result)
    assert (freed, previews) == (picture["size"], 11)
    assert not copies.copy_dir(data_dir, blob_id).exists() and not preview.exists()
