"""The owner's project delete holds the write lock from its look to its
delete: an attachment another connection makes from one of the project's
versions in between would otherwise make the delete fail on the versions'
foreign key."""

import sqlite3
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import as_user
from fastapi import FastAPI
from test_files_upload import new_project, query
from test_project_attach import JSON, seed, upload

from bungalow import deletion
from bungalow.db import connect, db_path


async def test_an_attachment_made_mid_delete_waits_for_the_lock(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed(app)
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"hello", "a.md")
    version_id = entry["latest"]["id"]
    path = db_path(app.state.settings.data_dir)
    deleter = await connect(path)
    other = await aiosqlite.connect(path, timeout=0.2)
    await other.execute("PRAGMA foreign_keys=ON")
    raced: list[str] = []
    real = deleter.execute

    async def race() -> None:
        try:
            await other.execute(
                "INSERT INTO attachments (id, user_uid, kind, filename, mime, size, created_at,"
                " version_id) VALUES ('late', 'alice', 'text', 'a.md', 'text/markdown', 5, 't',"
                " ?)",
                (version_id,),
            )
            await other.commit()
            raced.append("committed")
        except sqlite3.OperationalError as error:
            assert "locked" in str(error)
            await other.rollback()
            raced.append("locked")

    async def raced_first(sql: str, *args: Any) -> Any:
        await race()
        return await real(sql, *args)

    def racing_execute(sql: str, *args: Any) -> Any:
        # After the look at what references the versions, at the first DML.
        if sql.startswith("DELETE FROM projects") and not raced:
            return raced_first(sql, *args)
        return real(sql, *args)

    deleter.execute = racing_execute  # type: ignore[method-assign]
    try:
        assert not deleter.in_transaction
        deleted = await deletion.delete_project_rows(deleter, "alice", project_id)
        await deleter.commit()
    finally:
        await deleter.close()
        await other.close()
    assert raced == ["locked"]
    assert deleted.projects == 1
    assert await query(app, "SELECT COUNT(*) FROM projects WHERE id = ?", project_id) == [(0,)]
    assert await query(app, "SELECT COUNT(*) FROM attachments") == [(0,)]


async def test_the_route_deletes_a_project_under_its_own_lock(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(app)
    project_id = await new_project(client)
    await upload(client, project_id, b"hello", "a.md")
    held: list[bool] = []
    real = deletion.delete_project_rows

    async def watched(conn: aiosqlite.Connection, *args: Any) -> deletion.Deleted:
        held.append(conn.in_transaction)
        return await real(conn, *args)

    monkeypatch.setattr(deletion, "delete_project_rows", watched)
    response = await client.delete(f"/api/projects/{project_id}", headers=as_user("alice") | JSON)
    assert response.status_code == 204, response.text
    assert held == [True]
