"""Taking a turn's file changes back (``filestore.turn_changes`` and
``revert_turn``), as Undo, Stop, every early end, the unfinished-turn
sweeps and a chat's delete run it: the seven worked cases, judged by content
and liveness (an undone write or a revert's copy is never a later change);
a file the turn created deleted outright — with its unsent chips dropped
and its blobs unlinked — unless someone changed, renamed or moved it since;
the empty folders the turn made deleted deepest first; a deleted base
``lost``, a deleted file silent, a write-back adding nothing, the version
caps never binding; idempotence; ``return_to_draft``'s one transaction
(rolled back whole on a failure); the chat delete's lock; the versions'
provenance on the wire; logs with ids and counts only.

The tool writes here are made the way a step's commit makes them, through
the store functions (``write_text_blob``, ``resolve_for_write``,
``make_folders``, ``insert_entry``, ``choose_blob``, ``insert_version``)."""

import asyncio
import hashlib
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import as_user, make_settings, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_files_upload import execute, new_project, query
from test_project_attach import JSON, chat, folder, upload

from bungalow import filestore, turns
from bungalow.db import connect, db_path
from bungalow.main import create_app
from bungalow.streamhub import hub

ALICE = as_user("alice")


def now() -> str:
    return datetime.now(UTC).isoformat()


async def wait_until(check: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.01)


async def setup(app: FastAPI, client: httpx.AsyncClient) -> tuple[str, str]:
    """A project and a chat in it: ``(project id, conversation id)``."""
    await seed_model(app, vision=True, context_length=65536, max_output_tokens=4096)
    project_id = await new_project(client)
    return project_id, await chat(client, project_id)


async def title(app: FastAPI, conversation_id: str, text: str) -> None:
    await execute(app, "UPDATE conversations SET title = ? WHERE id = ?", text, conversation_id)


async def tool_write(
    app: FastAPI,
    project_id: str,
    conversation_id: str,
    turn_id: str,
    text: str,
    *,
    entry_id: str | None = None,
    path: str | None = None,
    message_id: str | None = None,
    action: str = "written",
) -> tuple[str, str]:
    """One committed tool write, made as a step's commit makes it: onto
    ``entry_id`` (the latest is its parent; the turn's first write's parent
    its base), or a new file at ``path`` with the folders it needs (action
    ``created``). ``(entry id, version id)``."""
    data_dir = app.state.settings.data_dir
    data = text.encode()
    blob_id = filestore.new_id()
    assert await asyncio.to_thread(
        filestore.write_text_blob,
        data_dir,
        blob_id,
        data,
        deadline=time.monotonic() + 5,
        cancel=threading.Event(),
    )
    conn = await connect(db_path(data_dir))
    try:
        await conn.execute("BEGIN IMMEDIATE")
        stamp = now()
        parent_version = base = None
        if entry_id is None:
            target = await filestore.resolve_for_write(conn, project_id, "alice", path)
            assert isinstance(target, filestore.WriteTarget) and not target.existing, target
            parent, _ = await filestore.make_folders(
                conn,
                project_id=project_id,
                uid="alice",
                parent_id=target.parent_id,
                missing=target.missing,
                now=stamp,
                created_turn_id=turn_id,
            )
            entry_id = await filestore.insert_entry(
                conn,
                project_id=project_id,
                uid="alice",
                parent_id=parent,
                name=target.name,
                key=target.key,
                kind="file",
                now=stamp,
                created_turn_id=turn_id,
            )
            action = "created"
        else:
            latest = await filestore.latest_version_row(conn, entry_id)
            assert latest is not None
            parent_version = base = latest["id"]
            async with conn.execute(
                "SELECT turn_base_version_id FROM project_file_versions WHERE turn_id = ?"
                " AND entry_id = ? AND message_id IS NOT NULL ORDER BY number LIMIT 1",
                (turn_id, entry_id),
            ) as cursor:
                earlier = await cursor.fetchone()
            if earlier is not None:
                base = earlier[0]
        chosen, _ = await filestore.choose_blob(
            conn,
            data_dir,
            uid="alice",
            blob_id=blob_id,
            sha256=hashlib.sha256(data).hexdigest(),
            size=len(data),
            quota=1 << 40,
            now=stamp,
        )
        version_id, _ = await filestore.insert_version(
            conn,
            project_id=project_id,
            uid="alice",
            entry_id=entry_id,
            blob_id=chosen,
            size=len(data),
            action=action,
            reader=filestore.text_reader(text),
            now=stamp,
            conversation_id=conversation_id,
            turn_id=turn_id,
            message_id=message_id or filestore.new_id(),
            parent_version_id=parent_version,
            turn_base_version_id=base,
        )
        await filestore.bump_activity(conn, project_id, [entry_id], stamp)
        await conn.commit()
        await filestore.drop_if_rowless(conn, data_dir, blob_id)
    finally:
        await conn.close()
    return entry_id, version_id


async def revert(app: FastAPI, conversation_id: str, turn_id: str) -> filestore.RevertReport:
    """``revert_turn`` in its own ``BEGIN IMMEDIATE``, the blobs it frees
    unlinked after the commit, as ``return_to_draft`` does."""
    data_dir = app.state.settings.data_dir
    conn = await connect(db_path(data_dir))
    try:
        await conn.execute("BEGIN IMMEDIATE")
        report = await filestore.revert_turn(conn, "alice", conversation_id, turn_id, now())
        await conn.commit()
    finally:
        await conn.close()
    filestore.unlink_blobs(data_dir, list(report.released))
    return report


async def changes(app: FastAPI, turn_id: str) -> list[filestore.FileChange]:
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        return await filestore.turn_changes(conn, "alice", turn_id)
    finally:
        await conn.close()


async def content(app: FastAPI, entry_id: str) -> bytes:
    """The file's latest visible version's bytes."""
    (blob_id,) = (
        await query(
            app,
            "SELECT blob_id FROM project_file_versions WHERE entry_id = ? AND hidden_at IS NULL"
            " ORDER BY number DESC LIMIT 1",
            entry_id,
        )
    )[0]
    return filestore.blob_path(app.state.settings.data_dir, blob_id).read_bytes()


async def history(app: FastAPI, entry_id: str) -> list[tuple[Any, ...]]:
    """``(number, action, undone, restored_from)`` oldest first."""
    return await query(
        app,
        "SELECT number, action, undone_at IS NOT NULL, restored_from FROM project_file_versions"
        " WHERE entry_id = ? ORDER BY number",
        entry_id,
    )


async def exists(app: FastAPI, entry_id: str) -> bool:
    return bool(await query(app, "SELECT 1 FROM project_entries WHERE id = ?", entry_id))


def item(entry_id: str, path: str, **extra: Any) -> dict[str, Any]:
    return {"file_id": entry_id, "path": path, **extra}


def report_of(report: filestore.RevertReport, **lists: list[dict[str, Any]]) -> None:
    expected = {name: [] for name in filestore.REPORT_LISTS} | lists
    assert report.out() == expected


YOU = {"kind": "you"}


# --- the worked cases ------------------------------------------------------------


async def test_case_1_stop_then_undo_goes_back_to_before_the_first_reply(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    await tool_write(app, project_id, cid, "T1", "two", entry_id=file_id)
    await tool_write(app, project_id, cid, "T2", "three", entry_id=file_id)
    stopped = await revert(app, cid, "T2")
    report_of(stopped, undone=[item(file_id, "a.md")])
    assert await content(app, file_id) == b"two"
    # v3 is undone and v4 a revert's copy: neither is a later change.
    undone = await revert(app, cid, "T1")
    report_of(undone, undone=[item(file_id, "a.md")])
    assert await content(app, file_id) == b"one"
    assert await history(app, file_id) == [
        (1, "uploaded", 0, None),
        (2, "written", 1, None),
        (3, "written", 1, None),
        (4, "reverted", 0, 2),
        (5, "reverted", 0, 1),
    ]


async def test_case_2_undo_then_undo_through_the_route(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    for content_text, message in (("two", "first"), ("three", "second")):
        sent = await client.post(
            f"/api/conversations/{cid}/messages", json={"content": message}, headers=ALICE
        )
        assert sent.status_code == 201, sent.text
        (turn_id,) = (
            await query(app, "SELECT id FROM messages WHERE content = ? AND role = 'user'", message)
        )[0]
        await tool_write(app, project_id, cid, turn_id, content_text, entry_id=file_id)
    for expected in (b"two", b"one"):
        response = await client.post(f"/api/conversations/{cid}/undo", headers=ALICE | JSON)
        assert response.status_code == 200, response.text
        assert await content(app, file_id) == expected
    assert [row[1:] for row in await history(app, file_id)] == [
        ("uploaded", 0, None),
        ("written", 1, None),
        ("written", 1, None),
        ("reverted", 0, 2),
        ("reverted", 0, 1),
    ]
    assert (await client.get(f"/api/conversations/{cid}", headers=ALICE)).json()[
        "draft"
    ] == "first\nsecond"


async def test_case_3_a_reply_that_wrote_on_top_of_your_change_puts_yours_back(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    await tool_write(app, project_id, cid, "T", "two", entry_id=file_id)
    await upload(client, project_id, b"mine", "a.md", on_conflict="replace")
    await tool_write(app, project_id, cid, "T", "two again", entry_id=file_id)
    (change,) = await changes(app, "T")
    assert change.out() == {
        "file_id": file_id,
        "path": "a.md",
        "created": False,
        "outcome": "to_later",
        "by": YOU,
        "to_number": 3,
    }
    report = await revert(app, cid, "T")
    report_of(report, to_later=[item(file_id, "a.md", to_number=3, by=YOU)])
    assert await content(app, file_id) == b"mine"
    assert await history(app, file_id) == [
        (1, "uploaded", 0, None),
        (2, "written", 1, None),
        (3, "replaced", 0, None),
        (4, "written", 1, None),
        (5, "reverted", 0, 3),
    ]


async def test_case_4_your_change_on_top_is_kept(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    await tool_write(app, project_id, cid, "T", "two", entry_id=file_id)
    await upload(client, project_id, b"mine", "a.md", on_conflict="replace")
    report = await revert(app, cid, "T")
    report_of(report, kept=[item(file_id, "a.md", why="changed", by=YOU)])
    assert await content(app, file_id) == b"mine"
    # Nothing added, and the reply's version stays in History, not undone.
    assert await history(app, file_id) == [
        (1, "uploaded", 0, None),
        (2, "written", 0, None),
        (3, "replaced", 0, None),
    ]


async def test_case_5_the_turns_first_version_deleted_still_goes_back_to_the_stored_base(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    _, v2 = await tool_write(app, project_id, cid, "T", "two", entry_id=file_id)
    await tool_write(app, project_id, cid, "T", "three", entry_id=file_id)
    gone = await client.delete(
        f"/api/projects/{project_id}/files/{file_id}/versions/{v2}", headers=ALICE | JSON
    )
    assert gone.status_code == 204
    report = await revert(app, cid, "T")
    report_of(report, undone=[item(file_id, "a.md")])
    assert await content(app, file_id) == b"one"
    assert [row[:2] for row in await history(app, file_id)] == [
        (1, "uploaded"),
        (3, "written"),
        (4, "reverted"),
    ]


async def test_case_5b_a_change_between_the_turns_writes_is_found_from_the_base(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """With the turn's first version deleted, a change of yours between its
    writes is still seen: later changes are counted from the stored base."""
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    _, v2 = await tool_write(app, project_id, cid, "T", "two", entry_id=file_id)
    await upload(client, project_id, b"mine", "a.md", on_conflict="replace")
    await tool_write(app, project_id, cid, "T", "two again", entry_id=file_id)
    await client.delete(
        f"/api/projects/{project_id}/files/{file_id}/versions/{v2}", headers=ALICE | JSON
    )
    report = await revert(app, cid, "T")
    report_of(report, to_later=[item(file_id, "a.md", to_number=3, by=YOU)])
    assert await content(app, file_id) == b"mine"


async def test_case_6_another_chats_write_that_was_itself_undone_is_no_change(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    other = await chat(client, project_id)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    await tool_write(app, project_id, cid, "T1", "two", entry_id=file_id)
    await tool_write(app, project_id, other, "T2", "three", entry_id=file_id)
    report_of(await revert(app, other, "T2"), undone=[item(file_id, "a.md")])
    assert await content(app, file_id) == b"two"
    report_of(await revert(app, cid, "T1"), undone=[item(file_id, "a.md")])
    assert await content(app, file_id) == b"one"


async def test_case_7_a_created_file_you_replaced_is_kept(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    file_id, _ = await tool_write(app, project_id, cid, "T", "draft", path="ideas.md")
    await upload(client, project_id, b"mine", "ideas.md", on_conflict="replace")
    (change,) = await changes(app, "T")
    assert (change.created, change.outcome, change.why) == (True, "keep", "changed")
    report_of(await revert(app, cid, "T"), kept=[item(file_id, "ideas.md", why="changed", by=YOU)])
    assert await content(app, file_id) == b"mine"


async def test_case_7b_had_the_reply_written_on_top_your_change_goes_back(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    file_id, _ = await tool_write(app, project_id, cid, "T", "draft", path="ideas.md")
    await upload(client, project_id, b"mine", "ideas.md", on_conflict="replace")
    await tool_write(app, project_id, cid, "T", "draft 2", entry_id=file_id)
    report = await revert(app, cid, "T")
    report_of(report, to_later=[item(file_id, "ideas.md", to_number=2, by=YOU)])
    assert await exists(app, file_id)
    assert await content(app, file_id) == b"mine"


# --- files the reply created ---------------------------------------------------------


async def test_a_created_file_is_deleted_with_every_version_and_its_blobs(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    file_id, _ = await tool_write(app, project_id, cid, "T", "first part", path="book.md")
    await tool_write(app, project_id, cid, "T", "first part\nsecond part", entry_id=file_id)
    blobs = {row[0] for row in await query(app, "SELECT id FROM file_blobs")}
    assert len(blobs) == 2
    report = await revert(app, cid, "T")
    report_of(report, removed=[item(file_id, "book.md")])
    assert set(report.released) == blobs
    assert not await exists(app, file_id)
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions") == [(0,)]
    assert await query(app, "SELECT COUNT(*) FROM file_blobs") == [(0,)]
    data_dir = app.state.settings.data_dir
    assert not any(filestore.blob_path(data_dir, blob).exists() for blob in blobs)


async def test_a_file_created_then_edited_by_a_later_turn_goes_whole_when_both_are_undone(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """T1 creates it, T2 edits it; Undo T2 puts v1 back, Undo T1 deletes the
    file with all three versions, the undone ones included."""
    project_id, cid = await setup(app, client)
    file_id, _ = await tool_write(app, project_id, cid, "T1", "one", path="x.md")
    await tool_write(app, project_id, cid, "T2", "two", entry_id=file_id)
    report_of(await revert(app, cid, "T2"), undone=[item(file_id, "x.md")])
    assert len(await history(app, file_id)) == 3
    report_of(await revert(app, cid, "T1"), removed=[item(file_id, "x.md")])
    assert not await exists(app, file_id)
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions") == [(0,)]


async def test_a_created_file_renamed_or_moved_since_is_kept(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    renamed, _ = await tool_write(app, project_id, cid, "T", "a", path="notes/a.md")
    moved, _ = await tool_write(app, project_id, cid, "T", "b", path="notes/b.md")
    recased, _ = await tool_write(app, project_id, cid, "T", "c", path="notes/c.md")
    untouched, _ = await tool_write(app, project_id, cid, "T", "d", path="notes/d.md")
    base = f"/api/projects/{project_id}/entries"
    assert (
        await client.put(f"{base}/{renamed}", json={"name": "kept.md"}, headers=ALICE | JSON)
    ).status_code == 200
    assert (
        await client.put(f"{base}/{recased}", json={"name": "C.md"}, headers=ALICE | JSON)
    ).status_code == 200
    moving = await client.post(
        f"{base}/move", json={"ids": [moved], "to": None}, headers=ALICE | JSON
    )
    assert moving.status_code == 200, moving.text
    report = await revert(app, cid, "T")
    report_of(
        report,
        removed=[item(untouched, "notes/d.md")],
        kept=[
            item(moved, "b.md", why="moved"),
            item(recased, "notes/C.md", why="moved"),
            item(renamed, "notes/kept.md", why="moved"),
        ],
    )
    assert [await exists(app, e) for e in (renamed, moved, recased, untouched)] == [
        True,
        True,
        True,
        False,
    ]
    # notes/ still holds two of them, so it stays.
    assert await query(app, "SELECT name FROM project_entries WHERE kind = 'folder'") == [
        ("notes",)
    ]
    # Put back where the turn made it, the file is the reply's again.
    await client.put(f"{base}/{renamed}", json={"name": "a.md"}, headers=ALICE | JSON)
    report_of(
        await revert(app, cid, "T"),
        removed=[item(renamed, "notes/a.md")],
        kept=[item(moved, "b.md", why="moved"), item(recased, "notes/C.md", why="moved")],
    )


async def test_the_empty_folders_the_turn_made_go_deepest_first(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    existing = await folder(client, project_id, "docs")
    file_id, _ = await tool_write(app, project_id, cid, "T", "x", path="docs/a/b/c/x.md")
    assert await query(
        app, "SELECT name FROM project_entries WHERE created_turn_id = 'T' ORDER BY name"
    ) == [("a",), ("b",), ("c",), ("x.md",)]
    report = await revert(app, cid, "T")
    report_of(report, removed=[item(file_id, "docs/a/b/c/x.md")])
    assert report.folders == 3
    # The folder that was there before the turn stays, empty or not.
    assert await query(app, "SELECT id FROM project_entries") == [(existing,)]


async def test_a_folder_you_put_a_file_into_renamed_or_moved_survives(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    kept_one, _ = await tool_write(app, project_id, cid, "T", "x", path="a/b/x.md")
    other, _ = await tool_write(app, project_id, cid, "T", "y", path="r/y.md")
    third, _ = await tool_write(app, project_id, cid, "T", "z", path="q/w/z.md")
    (a_id, b_id, r_id, q_id, w_id) = [
        (await query(app, "SELECT id FROM project_entries WHERE name = ?", name))[0][0]
        for name in ("a", "b", "r", "q", "w")
    ]
    await upload(client, project_id, b"mine", "mine.txt", folder_id=a_id)
    renamed = await client.put(
        f"/api/projects/{project_id}/entries/{r_id}",
        json={"name": "renamed"},
        headers=ALICE | JSON,
    )
    assert renamed.status_code == 200
    moved = await client.post(
        f"/api/projects/{project_id}/entries/move",
        json={"ids": [w_id], "to": None},
        headers=ALICE | JSON,
    )
    assert moved.status_code == 200, moved.text
    report = await revert(app, cid, "T")
    # The files in the folders you renamed or moved are yours now.
    report_of(
        report,
        removed=[item(kept_one, "a/b/x.md")],
        kept=[item(other, "renamed/y.md", why="moved"), item(third, "w/z.md", why="moved")],
    )
    # b and q: a holds your file, r was renamed and w moved (q, emptied, goes).
    assert report.folders == 2
    folders = await query(app, "SELECT id FROM project_entries WHERE kind = 'folder'")
    assert sorted(row[0] for row in folders) == sorted([a_id, r_id, w_id])
    assert not await exists(app, b_id) and not await exists(app, q_id)
    assert await exists(app, other) and await exists(app, third)


async def test_a_folder_the_reply_made_renamed_or_moved_keeps_what_the_reply_put_in_it(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    base = f"/api/projects/{project_id}/entries"
    renamed_file, _ = await tool_write(app, project_id, cid, "T", "x", path="r/s/x.md")
    moved_file, _ = await tool_write(app, project_id, cid, "T", "y", path="m/n/y.md")
    (r_id, s_id, m_id, n_id) = [
        (await query(app, "SELECT id FROM project_entries WHERE name = ?", name))[0][0]
        for name in ("r", "s", "m", "n")
    ]
    response = await client.put(f"{base}/{r_id}", json={"name": "mine"}, headers=ALICE | JSON)
    assert response.status_code == 200
    response = await client.post(
        f"{base}/move", json={"ids": [n_id], "to": None}, headers=ALICE | JSON
    )
    assert response.status_code == 200, response.text
    report = await revert(app, cid, "T")
    report_of(
        report,
        kept=[
            item(renamed_file, "mine/s/x.md", why="moved"),
            item(moved_file, "n/y.md", why="moved"),
        ],
    )
    # m, left empty where the reply made it, goes; r, s and n hold what is kept.
    assert report.folders == 1
    for entry_id in (r_id, s_id, n_id, renamed_file, moved_file):
        assert await exists(app, entry_id)
    assert not await exists(app, m_id)
    # Emptied by you, a folder under the one you renamed stays too.
    emptied, _ = await tool_write(app, project_id, cid, "U", "z", path="p/q/z.md")
    (p_id, q_id) = [
        (await query(app, "SELECT id FROM project_entries WHERE name = ?", name))[0][0]
        for name in ("p", "q")
    ]
    response = await client.put(f"{base}/{p_id}", json={"name": "P"}, headers=ALICE | JSON)
    assert response.status_code == 200
    response = await client.delete(f"{base}/{emptied}", headers=ALICE | JSON)
    assert response.status_code == 204, response.text
    report = await revert(app, cid, "U")
    assert not report and report.folders == 0
    assert await exists(app, p_id) and await exists(app, q_id)


async def test_a_folder_that_was_there_before_the_reply_protects_nothing_it_made(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    docs = await folder(client, project_id, "docs")
    file_id, _ = await tool_write(app, project_id, cid, "T", "x", path="docs/new/x.md")
    response = await client.put(
        f"/api/projects/{project_id}/entries/{docs}", json={"name": "papers"}, headers=ALICE | JSON
    )
    assert response.status_code == 200
    report = await revert(app, cid, "T")
    report_of(report, removed=[item(file_id, "papers/new/x.md")])
    assert report.folders == 1
    assert await query(app, "SELECT id FROM project_entries") == [(docs,)]


async def test_a_created_file_drops_its_unsent_chips_and_keeps_its_sent_versions(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    staged_id, staged_v = await tool_write(app, project_id, cid, "T", "staged", path="s.md")
    sent_id, sent_v = await tool_write(app, project_id, cid, "T", "sent", path="t.md")
    elsewhere = await chat(client, project_id)
    attached = await client.post(
        f"/api/projects/{project_id}/files/{staged_id}/versions/{staged_v}/attach",
        json={"conversation_id": elsewhere},
        headers=ALICE | JSON,
    )
    assert attached.status_code == 201, attached.text
    await execute(
        app,
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
        " VALUES ('m-sent', ?, 'user', 'look', 't', 'm-sent')",
        elsewhere,
    )
    await execute(
        app,
        "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
        " stored_path, token_estimate, created_at, version_id)"
        " VALUES ('a-sent', 'm-sent', 'alice', 'text', 't.md', 'text/plain', 4, NULL, 1, 't', ?)",
        sent_v,
    )
    report = await revert(app, cid, "T")
    report_of(
        report,
        removed=[item(staged_id, "s.md"), item(sent_id, "t.md")],
        dropped=[{"id": attached.json()["id"], "filename": "s.md"}],
    )
    assert await query(app, "SELECT id FROM attachments") == [("a-sent",)]
    # The sent version is detached, kept for its chat, and marked undone.
    assert await query(
        app, "SELECT entry_id, undone_at IS NOT NULL FROM project_file_versions WHERE id = ?",
        sent_v,
    ) == [(None, 1)]
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions") == [(1,)]


# --- the other outcomes ------------------------------------------------------------------


async def test_a_deleted_base_is_lost_and_a_deleted_file_is_silent(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    lost = await upload(client, project_id, b"one", "lost.md")
    await tool_write(app, project_id, cid, "T", "two", entry_id=lost["id"])
    deleted = await client.delete(
        f"/api/projects/{project_id}/files/{lost['id']}/versions?older_than="
        + (await query(app, "SELECT id FROM project_file_versions WHERE number = 2"))[0][0],
        headers=ALICE | JSON,
    )
    assert deleted.status_code == 200, deleted.text
    gone = await upload(client, project_id, b"one", "gone.md")
    await tool_write(app, project_id, cid, "T", "two", entry_id=gone["id"])
    removed = await client.delete(
        f"/api/projects/{project_id}/entries/{gone['id']}", headers=ALICE | JSON
    )
    assert removed.status_code == 204
    report = await revert(app, cid, "T")
    report_of(report, lost=[item(lost["id"], "lost.md", why="base_deleted")])
    assert await content(app, lost["id"]) == b"two"
    assert [row[2] for row in await history(app, lost["id"])] == [0]  # left as it was


async def test_a_hidden_base_is_lost_too(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    await tool_write(app, project_id, cid, "T", "two", entry_id=file_id)
    await execute(app, "UPDATE project_file_versions SET hidden_at = 't' WHERE number = 1")
    report_of(await revert(app, cid, "T"), lost=[item(file_id, "a.md", why="base_deleted")])


async def test_a_write_back_makes_no_version(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    await tool_write(app, project_id, cid, "T", "two", entry_id=file_id)
    await tool_write(app, project_id, cid, "T", "one", entry_id=file_id)
    (change,) = await changes(app, "T")
    assert (change.outcome, change.source) == ("undo", None)
    report_of(await revert(app, cid, "T"), undone=[item(file_id, "a.md")])
    assert await history(app, file_id) == [
        (1, "uploaded", 0, None),
        (2, "written", 1, None),
        (3, "written", 1, None),
    ]


async def test_a_revert_copies_the_base_and_is_never_refused_by_the_caps(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, "café\r\n".encode(), "a.md"))["id"]
    await tool_write(app, project_id, cid, "T", "two", entry_id=file_id)
    monkeypatch.setattr(filestore, "VERSIONS_PER_FILE_MAX", 2)
    monkeypatch.setattr(filestore, "VERSIONS_PER_PERSON_MAX", 2)
    report_of(await revert(app, cid, "T"), undone=[item(file_id, "a.md")])
    columns = (
        "blob_id, size, reader, reader_note, reader_rev, format, text_encoding, text_chars,"
        " pdf_pages, image_width, image_height"
    )
    base, copy = await query(
        app, f"SELECT {columns} FROM project_file_versions WHERE number IN (1, 3) ORDER BY number"
    )
    assert base == copy
    assert await query(
        app,
        "SELECT action, restored_from, conversation_id, turn_id, message_id, parent_version_id,"
        " turn_base_version_id, undone_at FROM project_file_versions WHERE number = 3",
    ) == [("reverted", 1, cid, "T", None, None, None, None)]


async def test_a_change_by_another_chat_names_it_and_a_deleted_chat_anonymously(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    planner = await chat(client, project_id)
    await title(app, planner, "Planner")
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    await tool_write(app, project_id, cid, "T1", "two", entry_id=file_id)
    await tool_write(app, project_id, planner, "T2", "three", entry_id=file_id)
    (change,) = await changes(app, "T1")
    assert (change.outcome, change.by) == (
        "keep",
        {"kind": "chat", "conversation_id": planner, "title": "Planner"},
    )
    deleted = await client.delete(f"/api/conversations/{planner}", headers=ALICE | JSON)
    assert deleted.status_code == 204
    report = await revert(app, cid, "T1")
    by = {"kind": "chat", "conversation_id": None, "title": None}
    report_of(report, kept=[item(file_id, "a.md", why="changed", by=by)])
    # A finished turn's writes stay with the chat's delete, as the files' history.
    assert await content(app, file_id) == b"three"


async def test_revert_twice_is_a_no_op(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id, cid = await setup(app, client)
    changed = (await upload(client, project_id, b"one", "a.md"))["id"]
    kept = (await upload(client, project_id, b"one", "k.md"))["id"]
    await tool_write(app, project_id, cid, "T", "two", entry_id=changed)
    await tool_write(app, project_id, cid, "T", "two", entry_id=kept)
    created, _ = await tool_write(app, project_id, cid, "T", "new", path="n/new.md")
    await upload(client, project_id, b"mine", "k.md", on_conflict="replace")
    first = await revert(app, cid, "T")
    assert (len(first.undone), len(first.removed), len(first.kept), first.folders) == (1, 1, 1, 1)
    rows = await query(app, "SELECT * FROM project_file_versions ORDER BY id")
    entries = await query(app, "SELECT * FROM project_entries ORDER BY id")
    second = await revert(app, cid, "T")
    # Only the kept file is judged again, and kept again.
    report_of(second, kept=[item(kept, "k.md", why="changed", by=YOU)])
    assert second.folders == 0 and not second.released
    assert await query(app, "SELECT * FROM project_file_versions ORDER BY id") == rows
    assert await query(app, "SELECT * FROM project_entries ORDER BY id") == entries
    assert not await exists(app, created)


async def test_turn_changes_reads_only_and_the_digest_follows_the_outcomes(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    await tool_write(app, project_id, cid, "T", "two", entry_id=file_id)
    created, _ = await tool_write(app, project_id, cid, "T", "x", path="b.md")
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        before = conn.total_changes
        found = await filestore.turn_changes(conn, "alice", "T")
        assert conn.total_changes == before and not conn.in_transaction
        assert [change.out() for change in found] == [
            {"file_id": file_id, "path": "a.md", "created": False, "outcome": "undo"},
            {"file_id": created, "path": "b.md", "created": True, "outcome": "remove"},
        ]
        digest = filestore.changes_digest(found)
        assert len(digest) == 16 and digest == filestore.changes_digest(reversed(found))
        assert await filestore.turn_changes(conn, "bob", "T") == []
        assert await filestore.turn_changes(conn, "alice", "other") == []
    finally:
        await conn.close()
    await upload(client, project_id, b"mine", "a.md", on_conflict="replace")
    assert filestore.changes_digest(await changes(app, "T")) != digest


async def test_the_revert_logs_ids_and_counts_never_a_path(
    app: FastAPI, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"zq7 old", "zq7-plan.md"))["id"]
    await tool_write(app, project_id, cid, "T", "zq7 new", entry_id=file_id)
    await tool_write(app, project_id, cid, "T", "zq7", path="zq7-dir/zq7.md")
    with caplog.at_level(logging.DEBUG, logger="bungalow"):
        report = await revert(app, cid, "T")
    assert report.undone and report.removed
    lines = [record.getMessage() for record in caplog.records]
    assert any(
        line.startswith(f"turn reverted conversation={cid} turn=T undone=1 to_later=0 removed=1")
        for line in lines
    ), lines
    assert not any("zq7" in line for line in lines), lines


# --- return_to_draft, the sweeps and the chat delete ----------------------------------


async def finished_turn(
    app: FastAPI, client: httpx.AsyncClient, cid: str, message: str
) -> tuple[str, list[dict[str, Any]]]:
    sent = await client.post(
        f"/api/conversations/{cid}/messages", json={"content": message}, headers=ALICE
    )
    assert sent.status_code == 201, sent.text
    (turn_id,) = (
        await query(
            app,
            "SELECT id FROM messages WHERE conversation_id = ? AND content = ? AND role = 'user'",
            cid,
            message,
        )
    )[0]
    return turn_id, sent.json()


async def unfinished(app: FastAPI, cid: str, turn_id: str, n: int = 1) -> str:
    """Make ``turn_id`` look like a hard kill mid-turn: its answer gone and
    a step with its tool row as the conversation's last rows. The tool
    row's id."""
    await execute(
        app, "DELETE FROM messages WHERE conversation_id = ? AND role = 'assistant'", cid
    )
    await execute(
        app,
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id,"
        " tool_calls) VALUES (?, ?, 'assistant', '', '9999-01-01T00:00:00', ?, '[]')",
        f"step-{n}",
        cid,
        turn_id,
    )
    await execute(
        app,
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id,"
        " tool_call_id, tool_name, tool_status) VALUES (?, ?, 'tool', 'ok',"
        " '9999-01-01T00:00:01', ?, 'c1', 'write_file', 'ok')",
        f"tool-{n}",
        cid,
        turn_id,
    )
    return f"tool-{n}"


async def test_return_to_draft_reverts_the_turn_and_hands_back_the_report(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    turn_id, _ = await finished_turn(app, client, cid, "edit it")
    await tool_write(app, project_id, cid, turn_id, "two", entry_id=file_id)
    created, _ = await tool_write(app, project_id, cid, turn_id, "new", path="new.md")
    (created_blob,) = (
        await query(app, "SELECT blob_id FROM project_file_versions WHERE entry_id = ?", created)
    )[0]
    data_dir = app.state.settings.data_dir
    conn = await connect(db_path(data_dir))
    try:
        assert not conn.in_transaction
        returned = await turns.return_to_draft(conn, cid, turn_id, "edit it", data_dir=data_dir)
        assert not conn.in_transaction
    finally:
        await conn.close()
    assert returned == [] and returned.dropped == []
    assert returned.files is not None
    report_of(
        returned.files, undone=[item(file_id, "a.md")], removed=[item(created, "new.md")]
    )
    assert await content(app, file_id) == b"one"
    assert not filestore.blob_path(data_dir, created_blob).exists()
    assert await query(app, "SELECT COUNT(*) FROM messages") == [(0,)]
    # A turn that wrote nothing has no report.
    other, _ = await finished_turn(app, client, cid, "just talk")
    conn = await connect(db_path(data_dir))
    try:
        assert (await turns.return_to_draft(conn, cid, other, "just talk")).files is None
    finally:
        await conn.close()


async def test_a_failed_revert_rolls_everything_back(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    turn_id, _ = await finished_turn(app, client, cid, "edit it")
    await tool_write(app, project_id, cid, turn_id, "two", entry_id=file_id)
    real = filestore.revert_turn

    async def half_then_fail(*args: Any, **kwargs: Any) -> filestore.RevertReport:
        await real(*args, **kwargs)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(filestore, "revert_turn", half_then_fail)
    versions = await query(app, "SELECT * FROM project_file_versions ORDER BY id")
    messages = await query(app, "SELECT * FROM messages ORDER BY id")
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        with pytest.raises(sqlite3.OperationalError):
            await turns.return_to_draft(conn, cid, turn_id, "edit it")
        assert not conn.in_transaction
    finally:
        await conn.close()
    assert await query(app, "SELECT * FROM project_file_versions ORDER BY id") == versions
    assert await query(app, "SELECT * FROM messages ORDER BY id") == messages
    assert await content(app, file_id) == b"two"
    # Nothing is wedged: the next attempt goes through.
    monkeypatch.setattr(filestore, "revert_turn", real)
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        await turns.return_to_draft(conn, cid, turn_id, "edit it")
    finally:
        await conn.close()
    assert await content(app, file_id) == b"one"


async def test_undo_through_the_route_reverts_and_deletes_what_the_reply_created(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    turn_id, _ = await finished_turn(app, client, cid, "rework it")
    await tool_write(app, project_id, cid, turn_id, "two", entry_id=file_id)
    created, _ = await tool_write(app, project_id, cid, turn_id, "x", path="out/x.md")
    response = await client.post(f"/api/conversations/{cid}/undo", headers=ALICE | JSON)
    assert response.status_code == 200, response.text
    assert response.json()["draft"] == "rework it"
    assert await content(app, file_id) == b"one"
    assert not await exists(app, created)
    assert await query(app, "SELECT COUNT(*) FROM project_entries") == [(1,)]


async def test_a_stop_mid_turn_reverts_the_committed_writes(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    from test_tool_loop import call, sse, step

    project_id, cid = await setup(app, client)
    await execute(app, "UPDATE model_settings SET tools = 1")
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    gate = asyncio.Event()
    step(fake_openai, call("list_files", {}, call_id="x1"))
    fake_openai.script_stream(["half", gate, " an answer"])
    task = asyncio.create_task(
        client.post(
            f"/api/conversations/{cid}/messages",
            json={"content": "stop me", "stream": True},
            headers=ALICE,
        )
    )
    await wait_until(lambda: hub.get(cid) is not None)
    await wait_until(lambda: any(e["type"] == "step" for e in hub.get(cid).events))
    ((turn_id, tool_row),) = await query(
        app, "SELECT turn_id, id FROM messages WHERE conversation_id = ? AND role = 'tool'", cid
    )
    await tool_write(app, project_id, cid, turn_id, "two", entry_id=file_id, message_id=tool_row)
    created, _ = await tool_write(
        app, project_id, cid, turn_id, "x", path="x.md", message_id=tool_row
    )
    try:
        cancel = await client.post(f"/api/conversations/{cid}/cancel", headers=ALICE | JSON)
        assert cancel.status_code == 200, cancel.text
    finally:
        gate.set()
    events = sse(await task)
    assert events[-1]["type"] == "cancelled"
    assert await content(app, file_id) == b"one"
    assert not await exists(app, created)
    assert await query(app, "SELECT COUNT(*) FROM messages WHERE conversation_id = ?", cid) == [
        (0,)
    ]


@pytest.mark.parametrize("end", ["project_mode_off", "internal"])
async def test_an_early_end_reverts_what_the_turn_wrote(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    end: str,
) -> None:
    """Every early end takes the turn back through the same rollback, Project
    Mode off included: the revert undoes the chat's own changes."""
    from conftest import set_project_mode
    from test_tool_loop import answer, call, sse, step

    from bungalow import tools

    project_id, cid = await setup(app, client)
    await execute(app, "UPDATE model_settings SET tools = 1")
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    real = tools.run_call

    async def write_then_end(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        result = await real(ctx, step_call, **kwargs)
        ((turn_id,),) = await query(
            app, "SELECT id FROM messages WHERE conversation_id = ? AND role = 'user'", cid
        )
        await tool_write(app, project_id, cid, turn_id, "two", entry_id=file_id)
        await tool_write(app, project_id, cid, turn_id, "x", path="made/x.md")
        if end == "internal":
            raise RuntimeError("mid-step")
        await set_project_mode(app, False)
        return result

    monkeypatch.setattr(tools, "run_call", write_then_end)
    step(fake_openai, call("list_files", {}, call_id="e1"))
    answer(fake_openai, "never sent")
    response = await client.post(
        f"/api/conversations/{cid}/messages",
        json={"content": "go", "stream": True},
        headers=ALICE,
    )
    last = sse(response)[-1]
    assert (last["type"], last["error"], last["draft"]) == ("error", end, "go")
    await set_project_mode(app, True)
    assert await content(app, file_id) == b"one"
    assert await query(app, "SELECT name FROM project_entries") == [("a.md",)]


async def test_the_shutdown_drain_reverts_a_running_turns_writes(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    from test_tool_loop import call, sse, step

    project_id, cid = await setup(app, client)
    await execute(app, "UPDATE model_settings SET tools = 1")
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    gate = asyncio.Event()
    step(fake_openai, call("list_files", {}, call_id="d1"))
    fake_openai.script_stream(["half", gate, " an answer"])
    task = asyncio.create_task(
        client.post(
            f"/api/conversations/{cid}/messages",
            json={"content": "drain me", "stream": True},
            headers=ALICE,
        )
    )
    await wait_until(lambda: hub.get(cid) is not None)
    await wait_until(lambda: any(e["type"] == "step" for e in hub.get(cid).events))
    ((turn_id,),) = await query(
        app, "SELECT id FROM messages WHERE conversation_id = ? AND role = 'user'", cid
    )
    await tool_write(app, project_id, cid, turn_id, "two", entry_id=file_id)
    try:
        await hub.drain()
    finally:
        gate.set()
    assert sse(await task)[-1]["type"] == "cancelled"
    assert await content(app, file_id) == b"one"


async def test_the_sweep_reverts_an_unfinished_turn_on_a_connection_holding_no_transaction(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    turn_id, _ = await finished_turn(app, client, cid, "edit it")
    tool_row = await unfinished(app, cid, turn_id)
    await tool_write(app, project_id, cid, turn_id, "two", entry_id=file_id, message_id=tool_row)
    data_dir = app.state.settings.data_dir
    conn = await connect(db_path(data_dir))
    try:
        assert await turns.unfinished_turns(conn) == [(cid, turn_id)]
        assert await turns.unfinished_turns(conn, [cid]) == [(cid, turn_id)]
        assert await turns.unfinished_turns(conn, []) == []
        assert not conn.in_transaction
        swept = await turns.sweep_unfinished(conn, data_dir, cid)
        assert not conn.in_transaction
    finally:
        await conn.close()
    assert swept.count == 1 and swept.files is not None
    report_of(swept.files, undone=[item(file_id, "a.md")])
    assert await content(app, file_id) == b"one"
    detail = (await client.get(f"/api/conversations/{cid}", headers=ALICE)).json()
    assert detail["messages"] == [] and detail["draft"] == "edit it"


async def test_the_send_pre_flight_sweep_reverts_the_turn_left_behind(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    turn_id, _ = await finished_turn(app, client, cid, "edit it")
    tool_row = await unfinished(app, cid, turn_id)
    await tool_write(app, project_id, cid, turn_id, "two", entry_id=file_id, message_id=tool_row)
    await finished_turn(app, client, cid, "next")
    assert await content(app, file_id) == b"one"


async def test_the_startup_sweep_reverts_and_a_failing_one_never_stops_the_app(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    turn_id, _ = await finished_turn(app, client, cid, "edit it")
    tool_row = await unfinished(app, cid, turn_id)
    await tool_write(app, project_id, cid, turn_id, "two", entry_id=file_id, message_id=tool_row)
    settings = make_settings(app.state.settings.data_dir)

    async def broken(*args: Any, **kwargs: Any) -> turns.Swept:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patched:
        patched.setattr(turns, "sweep_unfinished", broken)
        restarted = create_app(settings, transport=fake_openai.transport)
        with caplog.at_level(logging.ERROR, logger="bungalow"):
            async with restarted.router.lifespan_context(restarted):
                pass
    assert any("not swept at startup: OperationalError" in r.getMessage() for r in caplog.records)
    assert await content(app, file_id) == b"two"
    restarted = create_app(settings, transport=fake_openai.transport)
    async with restarted.router.lifespan_context(restarted):
        pass
    assert await content(app, file_id) == b"one"


async def test_one_turn_that_fails_at_startup_never_keeps_another_chats_turn(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    project_id, first = await setup(app, client)
    second = await chat(client, project_id)
    files = {}
    for n, (cid, name) in enumerate(((first, "a.md"), (second, "b.md"))):
        file_id = (await upload(client, project_id, b"one", name))["id"]
        turn_id, _ = await finished_turn(app, client, cid, f"edit {name}")
        tool_row = await unfinished(app, cid, turn_id, n)
        await tool_write(
            app, project_id, cid, turn_id, "two", entry_id=file_id, message_id=tool_row
        )
        files[cid] = file_id
    calls: list[str] = []
    revert_turn = filestore.revert_turn

    async def fails_once(conn: aiosqlite.Connection, uid: str, cid: str, *args: Any) -> Any:
        calls.append(cid)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return await revert_turn(conn, uid, cid, *args)

    settings = make_settings(app.state.settings.data_dir)
    with monkeypatch.context() as patched:
        patched.setattr(filestore, "revert_turn", fails_once)
        restarted = create_app(settings, transport=fake_openai.transport)
        with caplog.at_level(logging.ERROR, logger="bungalow"):
            async with restarted.router.lifespan_context(restarted):
                pass
    assert len(calls) == 2
    failed, swept = calls
    assert await content(app, files[failed]) == b"two"
    assert await content(app, files[swept]) == b"one"
    lines = [record.getMessage() for record in caplog.records]
    assert f"unfinished turn not swept conversation={failed}" in "\n".join(lines)
    assert not any("not swept at startup" in line for line in lines)
    # For one chat (a send's pre-flight) the failure is raised: it answers busy.
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        with monkeypatch.context() as patched:
            patched.setattr(filestore, "revert_turn", fails_once)
            calls.clear()
            with pytest.raises(sqlite3.OperationalError):
                await turns.sweep_unfinished(conn, app.state.settings.data_dir, failed)
    finally:
        await conn.close()
    assert await content(app, files[failed]) == b"two"


async def test_a_chat_delete_reverts_its_unfinished_turn_and_keeps_finished_ones(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    kept_chat = await chat(client, project_id)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    other_id = (await upload(client, project_id, b"one", "b.md"))["id"]
    finished, _ = await finished_turn(app, client, kept_chat, "finished")
    await tool_write(app, project_id, kept_chat, finished, "done", entry_id=other_id)
    turn_id, _ = await finished_turn(app, client, cid, "edit it")
    tool_row = await unfinished(app, cid, turn_id)
    await tool_write(app, project_id, cid, turn_id, "two", entry_id=file_id, message_id=tool_row)
    created, _ = await tool_write(
        app, project_id, cid, turn_id, "x", path="x.md", message_id=tool_row
    )
    for chat_id in (cid, kept_chat):
        response = await client.delete(f"/api/conversations/{chat_id}", headers=ALICE | JSON)
        assert response.status_code == 204, response.text
    assert await content(app, file_id) == b"one"
    assert not await exists(app, created)
    assert await content(app, other_id) == b"done"
    assert await query(
        app, "SELECT conversation_id, turn_id FROM project_file_versions WHERE action = 'written'"
    ) == [(None, finished), (None, turn_id)]


async def test_the_chat_delete_holds_the_write_lock_from_its_look_to_its_delete(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``delete_chat_rows`` takes ``BEGIN IMMEDIATE`` when its caller holds
    none: a leftover generation's step waits for it, then meets the deleted
    chat — nothing it tried stays."""
    project_id, cid = await setup(app, client)
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    turn_id, _ = await finished_turn(app, client, cid, "edit it")
    tool_row = await unfinished(app, cid, turn_id)
    await tool_write(app, project_id, cid, turn_id, "two", entry_id=file_id, message_id=tool_row)
    path = db_path(app.state.settings.data_dir)
    deleter = await connect(path)
    leftover = await aiosqlite.connect(path, timeout=0.2)
    real = turns.unfinished_turns
    locked_at_the_look: list[bool] = []

    async def look(*args: Any, **kwargs: Any) -> list[tuple[str, str]]:
        # Before anything is written: a step committing now would be missed.
        try:
            await leftover.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            locked_at_the_look.append(True)
        else:
            await leftover.rollback()
            locked_at_the_look.append(False)
        return await real(*args, **kwargs)

    monkeypatch.setattr(turns, "unfinished_turns", look)
    try:
        await leftover.execute("PRAGMA foreign_keys=ON")
        assert not deleter.in_transaction
        from bungalow import deletion

        await deletion.delete_chat_rows(deleter, "alice", [cid])
        assert locked_at_the_look == [True]
        assert deleter.in_transaction
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            await leftover.execute("BEGIN IMMEDIATE")
        await deleter.commit()
        with pytest.raises(sqlite3.IntegrityError):
            await leftover.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
                " VALUES ('late', ?, 'assistant', 'late', 't', ?)",
                (cid, turn_id),
            )
        await leftover.rollback()
    finally:
        await deleter.close()
        await leftover.close()
    assert await content(app, file_id) == b"one"
    assert await query(app, "SELECT COUNT(*) FROM messages") == [(0,)]


async def test_a_chat_delete_inside_the_callers_transaction_takes_no_second_lock(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    from bungalow import deletion

    _, cid = await setup(app, client)
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        await conn.execute("BEGIN IMMEDIATE")
        deleted = await deletion.delete_chat_rows(conn, "alice", [cid])
        await conn.commit()
    finally:
        await conn.close()
    assert deleted.chats == 1


# --- the versions' provenance on the wire --------------------------------------------


async def versions_of(client: httpx.AsyncClient, project_id: str, file_id: str) -> list[dict]:
    response = await client.get(
        f"/api/projects/{project_id}/files/{file_id}/versions", headers=ALICE
    )
    assert response.status_code == 200, response.text
    return response.json()["versions"]


async def test_version_out_says_who_wrote_it_and_what_it_was_made_from(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, cid = await setup(app, client)
    await title(app, cid, "Planner")
    uploaded = await upload(client, project_id, b"one", "a.md")
    file_id, v1 = uploaded["id"], uploaded["latest"]["id"]
    assert (
        uploaded["latest"]["writer"],
        uploaded["latest"]["applied"],
        uploaded["latest"]["previous_id"],
    ) == (None, False, None)
    _, v2 = await tool_write(app, project_id, cid, "T", "two", entry_id=file_id)
    _, v3 = await tool_write(app, project_id, cid, "T", "three", entry_id=file_id)
    newest, middle, oldest = await versions_of(client, project_id, file_id)
    writer = {"conversation_id": cid, "title": "Planner", "number": 1}
    keys = ("id", "action", "writer", "applied", "undone", "previous_id")
    assert {k: newest[k] for k in keys} == {
        "id": v3,
        "action": "written",
        "writer": writer,
        "applied": False,
        "undone": False,
        "previous_id": v2,
    }
    assert (newest["parent_version_id"], newest["turn_base_version_id"]) == (v2, v1)
    assert (middle["parent_version_id"], middle["turn_base_version_id"]) == (v1, v1)
    assert (oldest["writer"], oldest["parent_version_id"], oldest["undone"]) == (None, None, False)
    listing = await client.get(f"/api/projects/{project_id}/folders/root", headers=ALICE)
    assert listing.json()["entries"][0]["latest"]["writer"] == writer
    await revert(app, cid, "T")
    reverted, *rest = await versions_of(client, project_id, file_id)
    assert (reverted["action"], reverted["restored_from"], reverted["writer"]) == (
        "reverted",
        1,
        writer,
    )
    assert [v["undone"] for v in rest] == [True, True, False]
    # A version the user deletes changes previous_id to the nearest visible one.
    await client.delete(
        f"/api/projects/{project_id}/files/{file_id}/versions/{v3}", headers=ALICE | JSON
    )
    assert (await versions_of(client, project_id, file_id))[0]["previous_id"] == v2
    deleted = await client.delete(f"/api/conversations/{cid}", headers=ALICE | JSON)
    assert deleted.status_code == 204
    gone = {"conversation_id": None, "title": None, "number": None}
    assert (await versions_of(client, project_id, file_id))[0]["writer"] == gone


async def test_another_users_chat_title_never_rides_a_version(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id, _ = await setup(app, client)
    theirs = await chat(client, await new_project(client, uid="bob"), uid="bob")
    await title(app, theirs, "Bob's secret")
    file_id = (await upload(client, project_id, b"one", "a.md"))["id"]
    await tool_write(app, project_id, theirs, "T", "two", entry_id=file_id)
    newest = (await versions_of(client, project_id, file_id))[0]
    assert newest["writer"] == {"conversation_id": theirs, "title": None, "number": None}


# --- the wording that changed ------------------------------------------------------------


async def test_low_disk_says_uploads_and_file_changes_are_paused(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_files_upload import disk, put_file

    project_id = await new_project(client)
    disk(monkeypatch, 0)
    refused = await put_file(client, project_id, b"x", "a.txt")
    assert refused.status_code == 507
    assert refused.json()["detail"] == {
        "error": "low_disk",
        "message": "The server is low on disk space, so uploads and file changes are paused."
        " Tell the admin.",
    }


def test_the_actions_a_version_can_have() -> None:
    assert filestore.ACTIONS == {
        "uploaded",
        "replaced",
        "restored",
        "hand_edited",
        "created",
        "written",
        "edited",
        "appended",
        "reverted",
    }
