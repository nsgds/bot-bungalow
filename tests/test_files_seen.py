"""The Files tab's marks: a file whose deciding version (its newest visible
one neither taken back nor a revert's copy) a model's turn wrote after the
project's ``files_seen_at`` is ``changed_unseen`` in the listings, every
folder above it too, and counted on the project list; ``PUT …/files-seen``
moves the stamp (owner-scoped, Project-Mode gated, never backwards, never
activity; to the visit's listing's ``seen_upto`` when sent), answers the one
before (``previous``, a later listing's ``since``) and tells the feed. A
user upload, restore or rename never marks; an Undo leaves the version it
went back to deciding."""

import asyncio
import re
import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import as_user, set_project_mode
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from feed_fixtures import open_feed
from test_files_upload import execute, new_project, put_file, query
from test_revert import revert, setup, tool_write
from test_tool_loop import answer, call, project_chat, send, step
from test_write_undo import file_changes, undo

from bungalow import filestore, projects
from bungalow.db import connect, db_path

ALICE = as_user("alice")
JSON = {"Content-Type": "application/json"}


async def seen(
    client: httpx.AsyncClient, project_id: str, uid: str = "alice", **kwargs: Any
) -> httpx.Response:
    kwargs.setdefault("json", {})
    return await client.put(
        f"/api/projects/{project_id}/files-seen", headers=as_user(uid) | JSON, **kwargs
    )


async def listing(
    client: httpx.AsyncClient, project_id: str, folder: str = "root", **params: str
) -> dict[str, Any]:
    response = await client.get(
        f"/api/projects/{project_id}/folders/{folder}", params=params, headers=ALICE
    )
    assert response.status_code == 200, response.text
    return response.json()


def marked(found: dict[str, Any]) -> dict[str, bool]:
    return {entry["name"]: entry["changed_unseen"] for entry in found["entries"]}


async def marks(
    client: httpx.AsyncClient, project_id: str, folder: str = "root", **params: str
) -> dict[str, bool]:
    return marked(await listing(client, project_id, folder, **params))


async def tree(client: httpx.AsyncClient, project_id: str, **params: str) -> dict[str, bool]:
    response = await client.get(f"/api/projects/{project_id}/folders", params=params, headers=ALICE)
    assert response.status_code == 200, response.text
    return {folder["name"]: folder["changed_unseen"] for folder in response.json()["folders"]}


async def counts(client: httpx.AsyncClient, uid: str = "alice") -> dict[str, int]:
    response = await client.get("/api/projects", headers=as_user(uid))
    assert response.status_code == 200, response.text
    return {project["id"]: project["files_changed_unseen"] for project in response.json()}


async def uploaded(client: httpx.AsyncClient, project_id: str, name: str, data: bytes) -> str:
    response = await put_file(client, project_id, data, name, on_conflict="replace")
    assert response.status_code in (200, 201), response.text
    return response.json()["entry"]["id"]


async def stamp(app: FastAPI, project_id: str) -> str | None:
    return (await query(app, "SELECT files_seen_at FROM projects WHERE id = ?", project_id))[0][0]


# --- marks -------------------------------------------------------------------------------


async def test_a_model_write_after_the_last_look_is_marked_until_the_next(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, chat_id = await setup(app, client)
    assert await stamp(app, project_id) is None  # never looked
    notes = await uploaded(client, project_id, "notes.md", b"mine\n")
    assert await marks(client, project_id) == {"notes.md": False}  # an upload never marks
    await tool_write(app, project_id, chat_id, "t1", "theirs\n", entry_id=notes)
    # Never looked: any model write is marked.
    assert await marks(client, project_id) == {"notes.md": True}
    assert (await counts(client))[project_id] == 1

    response = await seen(client, project_id)
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"files_seen_at", "previous"}
    assert response.json()["files_seen_at"] == await stamp(app, project_id)
    assert response.json()["previous"] is None
    assert await marks(client, project_id) == {"notes.md": False}  # written before the look
    assert (await counts(client))[project_id] == 0

    await tool_write(app, project_id, chat_id, "t2", "again\n", entry_id=notes)
    await tool_write(app, project_id, chat_id, "t2", "fresh\n", path="fresh.md")
    assert await marks(client, project_id) == {"fresh.md": True, "notes.md": True}
    assert (await counts(client))[project_id] == 2
    # The person's own Replace decides now.
    await uploaded(client, project_id, "notes.md", b"mine again\n")
    assert await marks(client, project_id) == {"fresh.md": True, "notes.md": False}
    assert (await counts(client))[project_id] == 1


async def test_a_restore_or_a_rename_is_the_persons_own(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, chat_id = await setup(app, client)
    notes = await uploaded(client, project_id, "notes.md", b"v1\n")
    await seen(client, project_id)
    _, written = await tool_write(app, project_id, chat_id, "t1", "v2\n", entry_id=notes)
    renamed = await client.put(
        f"/api/projects/{project_id}/entries/{notes}", json={"name": "plan.md"}, headers=ALICE
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["changed_unseen"] is True  # a rename writes no version
    (first,) = await query(
        app, "SELECT id FROM project_file_versions WHERE entry_id = ? AND number = 1", notes
    )
    restored = await client.post(
        f"/api/projects/{project_id}/files/{notes}/versions/{first[0]}/restore",
        json={},
        headers=ALICE,
    )
    assert restored.status_code == 201, restored.text
    assert restored.json()["entry"]["changed_unseen"] is False
    assert await marks(client, project_id) == {"plan.md": False}
    assert restored.json()["entry"]["latest"]["id"] != written


async def test_an_undone_write_never_marks_and_the_version_it_went_back_to_decides(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, chat_id = await setup(app, client)
    notes = await uploaded(client, project_id, "notes.md", b"v1\n")
    other = await uploaded(client, project_id, "other.md", b"o1\n")
    await seen(client, project_id)
    # Taken back to the person's upload: a revert's copy, carrying the turn.
    await tool_write(app, project_id, chat_id, "t1", "v2\n", entry_id=notes)
    assert await marks(client, project_id) == {"notes.md": True, "other.md": False}
    await revert(app, chat_id, "t1")
    (copy,) = await query(
        app,
        "SELECT action, turn_id FROM project_file_versions WHERE entry_id = ? AND number = 3",
        notes,
    )
    assert copy == ("reverted", "t1")
    assert await marks(client, project_id) == {"notes.md": False, "other.md": False}
    # Taken back to an earlier model write the person hasn't seen: still marked.
    await tool_write(app, project_id, chat_id, "t2", "o2\n", entry_id=other)
    await tool_write(app, project_id, chat_id, "t3", "o3\n", entry_id=other)
    await revert(app, chat_id, "t3")
    assert await marks(client, project_id) == {"notes.md": False, "other.md": True}
    # The same bytes already there: no copy, the undone write is skipped.
    await tool_write(app, project_id, chat_id, "t4", "o2\n", entry_id=other)
    await seen(client, project_id)
    await tool_write(app, project_id, chat_id, "t5", "o5\n", entry_id=other)
    await tool_write(app, project_id, chat_id, "t5", "o2\n", entry_id=other)
    assert await marks(client, project_id) == {"notes.md": False, "other.md": True}
    await revert(app, chat_id, "t5")
    newest = await query(
        app,
        "SELECT number, undone_at IS NOT NULL FROM project_file_versions WHERE entry_id = ?"
        " ORDER BY number DESC LIMIT 1",
        other,
    )
    assert newest == [(7, 1)]
    assert await marks(client, project_id) == {"notes.md": False, "other.md": False}
    assert (await counts(client))[project_id] == 0


async def test_a_hidden_version_never_decides(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id, chat_id = await setup(app, client)
    notes = await uploaded(client, project_id, "notes.md", b"v1\n")
    await seen(client, project_id)
    _, written = await tool_write(app, project_id, chat_id, "t1", "v2\n", entry_id=notes)
    await execute(app, "UPDATE project_file_versions SET hidden_at = 't' WHERE id = ?", written)
    assert await marks(client, project_id) == {"notes.md": False}


async def test_a_folder_is_marked_when_any_file_below_it_is(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, chat_id = await setup(app, client)
    await tool_write(app, project_id, chat_id, "t0", "x\n", path="other/x.md")
    await seen(client, project_id)
    deep, _ = await tool_write(app, project_id, chat_id, "t1", "deep\n", path="docs/sub/deep.md")
    await tool_write(app, project_id, chat_id, "t1", "top\n", path="top.md")
    folders = {
        name: entry_id
        for entry_id, name in await query(
            app,
            "SELECT id, name FROM project_entries WHERE project_id = ? AND kind = 'folder'",
            project_id,
        )
    }
    assert await marks(client, project_id) == {
        "docs": True,
        "other": False,
        "top.md": True,
    }
    assert await marks(client, project_id, folders["docs"]) == {"sub": True}
    assert await marks(client, project_id, folders["sub"]) == {"deep.md": True}
    assert await marks(client, project_id, folders["other"]) == {"x.md": False}
    tree = (await client.get(f"/api/projects/{project_id}/folders", headers=ALICE)).json()
    assert {f["name"]: f["changed_unseen"] for f in tree["folders"]} == {
        "docs": True,
        "other": False,
        "sub": True,
    }
    assert (await counts(client))[project_id] == 2  # files only

    # A sibling file the person uploads leaves the folder's mark to the other.
    await put_file(client, project_id, b"mine\n", "mine.md", folder_id=folders["sub"])
    assert await marks(client, project_id, folders["sub"]) == {"deep.md": True, "mine.md": False}
    replaced = await put_file(
        client,
        project_id,
        b"replaced\n",
        "deep.md",
        folder_id=folders["sub"],
        on_conflict="replace",
    )
    assert replaced.json()["entry"]["id"] == deep
    assert await marks(client, project_id) == {"docs": False, "other": False, "top.md": True}

    await seen(client, project_id)
    assert await marks(client, project_id) == {"docs": False, "other": False, "top.md": False}
    tree = (await client.get(f"/api/projects/{project_id}/folders", headers=ALICE)).json()
    assert not any(f["changed_unseen"] for f in tree["folders"])


async def test_the_project_list_counts_each_projects_own(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, chat_id = await setup(app, client)
    quiet = await new_project(client, name="Quiet")
    theirs = await new_project(client, uid="bob")
    for n in range(3):
        await tool_write(app, project_id, chat_id, "t1", "x\n", path=f"f{n}.md")
    assert await counts(client) == {project_id: 3, quiet: 0}
    assert await counts(client, "bob") == {theirs: 0}
    detail = await client.get(f"/api/projects/{project_id}", headers=ALICE)
    assert detail.json()["files_changed_unseen"] == 3
    renamed = await client.put(
        f"/api/projects/{project_id}", json={"name": "Renamed"}, headers=ALICE
    )
    assert renamed.json()["files_changed_unseen"] == 3
    created = await client.post("/api/projects", json={"name": "New"}, headers=ALICE)
    assert created.json()["files_changed_unseen"] == 0


# --- the PUT ---------------------------------------------------------------------------


async def test_the_put_is_the_owners_and_never_activity(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, chat_id = await setup(app, client)
    await tool_write(app, project_id, chat_id, "t1", "x\n", path="x.md")
    before = (await query(app, "SELECT updated_at FROM projects WHERE id = ?", project_id))[0]
    listed = (await client.get(f"/api/projects/{project_id}", headers=ALICE)).json()

    for uid, target in (("bob", project_id), ("alice", filestore.new_id()), ("alice", "nope")):
        response = await seen(client, target, uid=uid)
        assert (response.status_code, response.json()) == (404, {"detail": "project not found"})
    assert await stamp(app, project_id) is None
    assert await marks(client, project_id) == {"x.md": True}

    for kwargs in (
        {"json": None},
        {"json": {"at": "now"}},
        {"content": b"{"},
        {"json": []},
        {"json": {"seen_upto": "now"}},
        {"json": {"seen_upto": "2026-10-01T12:00:00"}},
        {"json": {"seen_upto": 5}},
    ):
        response = await seen(client, project_id, **kwargs)
        assert response.status_code == 422, (kwargs, response.text)
    assert await stamp(app, project_id) is None

    first = (await seen(client, project_id)).json()
    second = (await seen(client, project_id)).json()
    assert first["previous"] is None
    assert second["previous"] == first["files_seen_at"] <= second["files_seen_at"]
    assert (await query(app, "SELECT updated_at FROM projects WHERE id = ?", project_id))[
        0
    ] == before
    after = (await client.get(f"/api/projects/{project_id}", headers=ALICE)).json()
    assert after["last_active"] == listed["last_active"]
    assert after["updated_at"] == listed["updated_at"]

    # Never backwards: a stamp ahead of the clock stays.
    await execute(
        app,
        "UPDATE projects SET files_seen_at = '2999-01-01T00:00:00.000000+00:00' WHERE id = ?",
        project_id,
    )
    response = await seen(client, project_id)
    ahead = "2999-01-01T00:00:00.000000+00:00"
    assert response.json() == {"files_seen_at": ahead, "previous": ahead}


async def test_the_put_refuses_while_project_mode_is_off(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    await set_project_mode(app, False)
    response = await seen(client, project_id)
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "project_mode_off"
    assert await stamp(app, project_id) is None
    await set_project_mode(app, True)
    assert (await seen(client, project_id)).status_code == 200


async def test_the_put_tells_the_owners_feed(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    bobs = await new_project(client, uid="bob")
    async with open_feed(app) as stream, open_feed(app, "bob") as theirs:
        await stream.until("snapshot")
        await theirs.until("snapshot")
        assert (await seen(client, project_id, uid="bob")).status_code == 404
        assert (await seen(client, project_id)).status_code == 200
        assert await stream.event() == {"type": "files", "project": project_id}
        assert (await seen(client, bobs, uid="bob")).status_code == 200
        # The first thing bob hears is his own.
        assert await theirs.event() == {"type": "files", "project": bobs}


async def test_since_lists_the_marks_as_of_the_visits_own_stamp(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, chat_id = await setup(app, client)
    await seen(client, project_id)
    await tool_write(app, project_id, chat_id, "t1", "deep\n", path="docs/deep.md")
    await tool_write(app, project_id, chat_id, "t1", "top\n", path="top.md")
    ((docs,),) = await query(app, "SELECT id FROM project_entries WHERE name = 'docs'")
    visit = (await seen(client, project_id)).json()
    since = visit["previous"]
    assert since is not None and since < visit["files_seen_at"]

    assert await marks(client, project_id) == {"docs": False, "top.md": False}
    assert await marks(client, project_id, since=since) == {"docs": True, "top.md": True}
    assert await marks(client, project_id, docs, since=since) == {"deep.md": True}
    assert await marks(client, project_id, docs) == {"deep.md": False}
    assert await tree(client, project_id, since=since) == {"docs": True}
    assert await tree(client, project_id) == {"docs": False}
    # The same instant in another offset, or as Z.
    ahead = datetime.fromisoformat(since).astimezone(timezone(timedelta(hours=9))).isoformat()
    assert await marks(client, project_id, since=ahead) == {"docs": True, "top.md": True}
    zulu = since.replace("+00:00", "Z")
    assert await marks(client, project_id, since=zulu) == {"docs": True, "top.md": True}
    # Never looked, as a stamp before any.
    floor = "0001-01-01T00:00:00+00:00"
    assert await marks(client, project_id, since=floor) == {"docs": True, "top.md": True}
    # Only that response: the stamp and the project list's count stay.
    assert await stamp(app, project_id) == visit["files_seen_at"]
    assert (await counts(client))[project_id] == 0

    for url in (f"folders/{docs}", "folders/root", "folders"):
        for bad in (
            "yesterday",
            "2026-10-01T12:00:00",
            "",
            "2026-13-01T00:00:00+00:00",
            "0001-01-01T00:00:00+05:00",
        ):
            response = await client.get(
                f"/api/projects/{project_id}/{url}", params={"since": bad}, headers=ALICE
            )
            assert response.status_code == 422, (url, bad, response.text)
        response = await client.get(
            f"/api/projects/{project_id}/{url}", params={"since": since}, headers=as_user("bob")
        )
        assert (response.status_code, response.json()) == (404, {"detail": "project not found"})


async def test_the_put_clears_only_what_the_visits_listing_could_show(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, chat_id = await setup(app, client)
    notes = await uploaded(client, project_id, "notes.md", b"mine\n")
    assert (await listing(client, project_id))["seen_upto"] is None  # no model write yet
    await tool_write(app, project_id, chat_id, "t1", "x\n", path="shown.md")
    ((written,),) = await query(
        app, "SELECT created_at FROM project_file_versions WHERE turn_id = 't1'"
    )
    visit = await listing(client, project_id)
    assert visit["seen_upto"] == written
    assert marked(visit) == {"notes.md": False, "shown.md": True}
    # Committed after the visit's listing was read, stamped before the PUT.
    await tool_write(app, project_id, chat_id, "t2", "theirs\n", entry_id=notes)

    response = await seen(client, project_id, json={"seen_upto": visit["seen_upto"]})
    assert response.status_code == 200, response.text
    assert response.json() == {"files_seen_at": filestore.iso_stamp(written), "previous": None}
    assert await marks(client, project_id) == {"notes.md": True, "shown.md": False}
    assert (await counts(client))[project_id] == 1
    # Control: without it the PUT stamps the time now, which clears the late write too.
    await seen(client, project_id)
    assert await marks(client, project_id) == {"notes.md": False, "shown.md": False}


async def test_a_put_waiting_on_a_steps_lock_leaves_that_steps_write_marked(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, chat_id = await setup(app, client)
    notes = await uploaded(client, project_id, "notes.md", b"mine\n")
    await tool_write(app, project_id, chat_id, "t0", "x\n", path="shown.md")
    visit = await listing(client, project_id)
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        # A step takes the write lock and stamps its version, as turnrun does.
        await conn.execute("BEGIN IMMEDIATE")
        stamped = datetime.now(UTC).isoformat()
        latest = await filestore.latest_version_row(conn, notes)
        assert latest is not None
        await filestore.insert_version(
            conn,
            project_id=project_id,
            uid="alice",
            entry_id=notes,
            blob_id=latest["blob_id"],
            size=latest["size"],
            action="written",
            reader=filestore.text_reader("mine\n"),
            now=stamped,
            conversation_id=chat_id,
            turn_id="t1",
            message_id=filestore.new_id(),
            parent_version_id=latest["id"],
            turn_base_version_id=latest["id"],
        )
        put = asyncio.create_task(seen(client, project_id, json={"seen_upto": visit["seen_upto"]}))
        await asyncio.sleep(0.3)
        assert not put.done()  # waiting on the step's lock
        await conn.commit()
    finally:
        await conn.close()
    response = await put
    assert response.status_code == 200, response.text
    assert response.json()["files_seen_at"] < filestore.iso_stamp(stamped)
    assert await marks(client, project_id) == {"notes.md": True, "shown.md": False}


async def test_a_put_that_cant_have_the_write_lock_is_503_busy(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    before = await stamp(app, project_id)
    lock = sqlite3.connect(db_path(app.state.settings.data_dir), isolation_level=None)
    real = projects.owned_project

    async def then_locked(project: str, identity: Any, db: aiosqlite.Connection) -> Any:
        found = await real(project, identity, db)
        await db.execute("PRAGMA busy_timeout = 50")
        lock.execute("BEGIN IMMEDIATE")
        return found

    monkeypatch.setattr(projects, "owned_project", then_locked)
    try:
        response = await seen(client, project_id)
        assert (response.status_code, response.json()) == (503, {"detail": {"error": "busy"}})
    finally:
        if lock.in_transaction:
            lock.execute("ROLLBACK")
        lock.close()
    monkeypatch.setattr(projects, "owned_project", real)
    assert await stamp(app, project_id) == before
    assert (await seen(client, project_id)).status_code == 200


async def test_a_null_seen_upto_moves_nothing_and_a_future_one_stops_at_now(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, chat_id = await setup(app, client)
    response = await seen(client, project_id, json={"seen_upto": None})
    assert response.json() == {"files_seen_at": None, "previous": None}
    assert await stamp(app, project_id) is None
    await tool_write(app, project_id, chat_id, "t1", "a\n", path="a.md")
    assert await marks(client, project_id) == {"a.md": True}

    response = await seen(client, project_id, json={"seen_upto": "2999-01-01T00:00:00Z"})
    assert response.json()["previous"] is None
    assert response.json()["files_seen_at"] <= datetime.now(UTC).isoformat(timespec="microseconds")
    await tool_write(app, project_id, chat_id, "t2", "b\n", path="b.md")
    assert await marks(client, project_id) == {"a.md": False, "b.md": True}


class _Recording:
    """A connection that keeps what it was asked to run."""

    def __init__(self, db: aiosqlite.Connection) -> None:
        self.db = db
        self.ran: list[tuple[str, Any]] = []

    def execute(self, sql: str, params: Any = ()) -> Any:
        self.ran.append((sql, params))
        return self.db.execute(sql, params)


async def test_the_marks_queries_reach_versions_through_the_project(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """The app never runs ANALYZE: through idx_versions_turn the planner
    walks every model version the person has, in every project."""
    project_id = await new_project(client)
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        recording = _Recording(db)
        await filestore.changed_unseen(recording, project_id, "alice")  # type: ignore[arg-type]
        await filestore.changed_unseen_counts(recording, "alice")  # type: ignore[arg-type]
        await filestore.changed_unseen_counts(recording, "alice", project_id)  # type: ignore[arg-type]
        await filestore.seen_upto(recording, project_id, "alice")  # type: ignore[arg-type]
        assert len(recording.ran) == 4
        for sql, params in recording.ran:
            async with db.execute(f"EXPLAIN QUERY PLAN {sql}", params) as cursor:
                plan = [row[3] for row in await cursor.fetchall()]
            assert not any("idx_versions_turn" in line for line in plan), plan
            versions = [
                n
                for n, line in enumerate(plan)
                if "idx_versions_project (project_id=? AND owner_uid=?)" in line
            ]
            assert versions, plan
            if " FROM projects p" in sql:
                driving = [
                    n for n, line in enumerate(plan) if re.match(r"SEARCH (TABLE )?p ", line)
                ]
                assert driving and driving[0] < versions[0], plan
    finally:
        await db.close()


# --- the real path -----------------------------------------------------------------------


async def test_a_reply_that_writes_marks_the_file_and_its_undo_clears_it(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    project_id, chat_id = await project_chat(app, client)
    assert (await seen(client, project_id)).status_code == 200
    folder = (await query(app, "SELECT id FROM project_entries WHERE name = 'notes'"))[0][0]
    assert await marks(client, project_id) == {"notes": False}
    step(
        fake_openai,
        call(
            "edit_file",
            {"path": "notes/plan.md", "old_text": "plan line 1\n", "new_text": "PLAN LINE 1\n"},
            call_id="e1",
        ),
    )
    answer(fake_openai, "done")
    async with open_feed(app) as stream:
        await stream.until("snapshot")
        response = await send(client, chat_id, "fix line one")
        assert response.status_code == 201, response.text
        await stream.until("files", project=project_id)
    assert await marks(client, project_id) == {"notes": True}
    assert await marks(client, project_id, folder) == {"plan.md": True}
    assert (await counts(client))[project_id] == 1

    body = response.json()
    preview = (await file_changes(client, chat_id)).json()
    undone = await undo(
        client,
        chat_id,
        user_id=body["turn_id"],
        reply_id=body["assistant_message"]["id"],
        files=preview["digest"],
    )
    assert undone.status_code == 200, undone.text
    assert await marks(client, project_id, folder) == {"plan.md": False}
    assert await marks(client, project_id) == {"notes": False}
    assert (await counts(client))[project_id] == 0
