"""M9.4: moving entries between folders (``POST …/entries/move``) — plain
moves carrying their subtrees, the refusals, unchanged / gone / nested ids,
the 409 and its answers (decisions, standing choices per kind, a stateless
resend), Keep both naming, Merge and its recursion, the activity rule, the
limits a move never meets, the largest legal body, the name-index backstop.
A move never replaces: a clash is kept both, skipped or merged."""

import json
import sqlite3
from typing import Any

import httpx
import pytest
from conftest import as_user
from fastapi import FastAPI
from test_attachments import insert_byteless
from test_files_routes import delete, mkdir, upload
from test_files_upload import (
    MIB,
    add_folder,
    assert_consistent,
    disk,
    execute,
    new_project,
    put_file,
    put_limits,
    query,
)

from bungalow import filestore
from bungalow.db import connect, db_path
from bungalow.routes import files as files_routes

COUNTS = ("moved", "merged", "unchanged", "gone", "kept_both", "skipped")


def counts(**values: int) -> dict[str, int]:
    return dict.fromkeys(COUNTS, 0) | values


async def move(
    client: httpx.AsyncClient,
    project_id: str,
    ids: list[str],
    to: str | None,
    on_conflict: dict[str, str] | None = None,
    decisions: dict[str, str] | None = None,
    uid: str = "alice",
) -> httpx.Response:
    body: dict[str, Any] = {"ids": ids, "to": to}
    if on_conflict is not None:
        body["on_conflict"] = on_conflict
    if decisions is not None:
        body["decisions"] = decisions
    return await client.post(
        f"/api/projects/{project_id}/entries/move", json=body, headers=as_user(uid)
    )


def moved(response: httpx.Response) -> dict[str, int]:
    assert response.status_code == 200, response.text
    return response.json()


def asked(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "move_conflicts" and detail["message"]
    return detail


async def folder(
    client: httpx.AsyncClient, project_id: str, name: str, parent: str | None = None
) -> str:
    response = await mkdir(client, project_id, name, parent=parent)
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def snapshot(app: FastAPI) -> tuple[list[tuple[Any, ...]], ...]:
    return (
        await query(app, "SELECT * FROM project_entries ORDER BY id"),
        await query(app, "SELECT * FROM project_file_versions ORDER BY id"),
        await query(app, "SELECT * FROM file_blobs ORDER BY id"),
        await query(app, "SELECT id, updated_at FROM projects ORDER BY id"),
    )


async def place(app: FastAPI, entry_id: str) -> tuple[Any, ...] | None:
    """``(parent_id, name)`` of the entry, or None when it is gone."""
    rows = await query(app, "SELECT parent_id, name FROM project_entries WHERE id = ?", entry_id)
    return rows[0] if rows else None


async def children(app: FastAPI, project_id: str, parent: str | None) -> dict[str, str]:
    """name → id of the folder's entries."""
    rows = await query(
        app,
        "SELECT name, id FROM project_entries WHERE project_id = ? AND COALESCE(parent_id, '') = ?",
        project_id,
        parent or "",
    )
    return dict(rows)


async def add_folders(
    app: FastAPI, project_id: str, names: list[str], parent: str | None = None
) -> list[str]:
    ids = [filestore.new_id() for _ in names]
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.executemany(
            "INSERT INTO project_entries (id, project_id, owner_uid, parent_id, kind, name,"
            " name_key, created_at, updated_at)"
            " VALUES (?, ?, 'alice', ?, 'folder', ?, ?, 't', 't')",
            [
                (entry_id, project_id, parent, name, filestore.name_key(name))
                for entry_id, name in zip(ids, names, strict=True)
            ],
        )
        await db.commit()
    finally:
        await db.close()
    return ids


async def count_bumps(app: FastAPI) -> None:
    """Every write of ``projects.updated_at`` from here on leaves a row in
    ``bumps``."""
    await execute(app, "CREATE TABLE bumps (project_id TEXT)")
    await execute(
        app,
        "CREATE TRIGGER count_bumps AFTER UPDATE OF updated_at ON projects"
        " BEGIN INSERT INTO bumps VALUES (NEW.id); END",
    )


async def bumps(app: FastAPI) -> int:
    count = (await query(app, "SELECT COUNT(*) FROM bumps"))[0][0]
    await execute(app, "DELETE FROM bumps")
    return count


# --- plain moves ------------------------------------------------------------------


async def test_a_plain_move_carries_its_subtree_and_keeps_ids_versions_and_references(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    docs = await folder(client, project_id, "docs")
    sub = await folder(client, project_id, "sub", parent=docs)
    notes = await upload(client, project_id, b"one", "notes.md", folder_id=docs)
    await upload(client, project_id, b"two", "notes.md", folder_id=docs, on_conflict="replace")
    deep = await upload(client, project_id, b"deep", "deep.txt", folder_id=sub)
    loose = await upload(client, project_id, b"loose", "loose.txt")
    archive = await folder(client, project_id, "archive")
    attachment = await insert_byteless(app.state.settings.data_dir, notes["latest"]["id"])
    versions = await query(app, "SELECT * FROM project_file_versions ORDER BY id")
    stamps = dict(await query(app, "SELECT id, updated_at FROM project_entries"))
    before = (await query(app, "SELECT updated_at FROM projects"))[0][0]

    assert moved(await move(client, project_id, [docs, loose["id"]], archive)) == counts(moved=2)
    assert await place(app, docs) == (archive, "docs")
    assert await place(app, loose["id"]) == (archive, "loose.txt")
    assert await place(app, sub) == (docs, "sub")
    assert await place(app, notes["id"]) == (docs, "notes.md")
    assert await place(app, deep["id"]) == (sub, "deep.txt")
    assert await query(app, "SELECT * FROM project_file_versions ORDER BY id") == versions
    assert await query(app, "SELECT version_id FROM attachments WHERE id = ?", attachment) == [
        (notes["latest"]["id"],)
    ]
    after = dict(await query(app, "SELECT id, updated_at FROM project_entries"))
    assert after[docs] > stamps[docs] and after[loose["id"]] > stamps[loose["id"]]
    for untouched in (sub, notes["id"], deep["id"], archive):  # the destination too
        assert after[untouched] == stamps[untouched]
    assert (await query(app, "SELECT updated_at FROM projects"))[0][0] > before
    back = await move(client, project_id, [docs], None)
    assert moved(back) == counts(moved=1)
    assert await place(app, docs) == (None, "docs")
    await assert_consistent(app)


async def test_unchanged_gone_and_nested_ids(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    other = await new_project(client, name="Other")
    bobs = await new_project(client, uid="bob")
    dest = await folder(client, project_id, "dest")
    already = await upload(client, project_id, b"a", "a.txt", folder_id=dest)
    docs = await folder(client, project_id, "docs")
    inner = await upload(client, project_id, b"i", "inner.txt", folder_id=docs)
    deleted = await upload(client, project_id, b"d", "deleted.txt")
    removed = await delete(client, f"/api/projects/{project_id}/entries/{deleted['id']}")
    assert removed.status_code == 204
    elsewhere = await upload(client, other, b"o", "o.txt")
    his = await upload(client, bobs, b"b", "b.txt", uid="bob")
    ids = [already["id"], docs, inner["id"], docs, deleted["id"], elsewhere["id"], his["id"]]
    result = moved(await move(client, project_id, [*ids, "move"], dest))
    assert result == counts(moved=1, unchanged=1, gone=4)
    assert await place(app, inner["id"]) == (docs, "inner.txt")  # went with its folder
    assert await place(app, docs) == (dest, "docs")
    # A deleted id, another person's and another project's read the same.
    await count_bumps(app)
    answers = [
        (await move(client, project_id, [gone], dest)).json()
        for gone in (deleted["id"], his["id"], elsewhere["id"])
    ]
    assert answers == [counts(gone=1)] * 3
    assert moved(await move(client, project_id, [docs, already["id"]], dest)) == counts(
        unchanged=2
    )
    assert await bumps(app) == 0
    assert await place(app, his["id"]) == (None, "b.txt")
    assert await place(app, elsewhere["id"]) == (None, "o.txt")


# --- refusals ---------------------------------------------------------------------


async def test_every_refusal_refuses_the_whole_request_and_writes_nothing(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    other = await new_project(client, name="Other")
    docs = await folder(client, project_id, "docs")
    sub = await folder(client, project_id, "sub", parent=docs)
    elsewhere = await folder(client, project_id, "elsewhere")
    twin = await upload(client, project_id, b"x", "Notes.md", folder_id=elsewhere)
    notes = await upload(client, project_id, b"y", "notes.md")
    loose = await upload(client, project_id, b"z", "loose.txt")
    theirs = await folder(client, other, "theirs")
    before = await snapshot(app)

    def refused(response: httpx.Response, status: int, error: Any) -> None:
        assert response.status_code == status, response.text
        detail = response.json()["detail"]
        assert (detail if isinstance(detail, str) else detail["error"]) == error

    refused(await move(client, project_id, [docs, loose["id"]], docs), 422, "into_itself")
    refused(await move(client, project_id, [docs], sub), 422, "into_itself")
    refused(
        await move(client, project_id, [notes["id"], twin["id"]], sub), 422, "duplicate_names"
    )
    too_many = [filestore.new_id() for _ in range(filestore.ENTRIES_PER_PROJECT_MAX + 1)]
    response = await move(client, project_id, too_many, None)
    refused(response, 422, "too_many_items")
    assert response.json()["detail"]["max"] == filestore.ENTRIES_PER_PROJECT_MAX
    answers = {filestore.new_id(): "skip" for _ in range(filestore.BATCH_MAX + 1)}
    response = await move(client, project_id, [loose["id"]], docs, decisions=answers)
    refused(response, 422, "too_many_items")
    assert response.json()["detail"]["max"] == filestore.BATCH_MAX
    for to in (loose["id"], filestore.new_id(), theirs, "root"):
        refused(await move(client, project_id, [notes["id"]], to), 404, "folder not found")
    for bad in ({"merge": "replace"}, {"file": "merge"}, {"file": "replace"}):
        response = await move(client, project_id, [loose["id"]], docs, on_conflict=bad)
        assert response.status_code == 422, bad  # FastAPI's: a move never replaces
    response = await move(client, project_id, [loose["id"]], docs, decisions={docs: "replace"})
    assert response.status_code == 422
    assert await snapshot(app) == before
    # Nothing refused for the same ids when they fit: the control.
    assert moved(await move(client, project_id, [loose["id"]], docs)) == counts(moved=1)


async def test_depth_counts_as_uploads_count_it(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    parent = None
    for level in range(filestore.DEPTH_MAX - 1):
        parent = await add_folder(app, project_id, f"l{level}", parent=parent)
    one = await add_folder(app, project_id, "one")
    await upload(client, project_id, b"x", "leaf.txt", folder_id=one)  # a file adds no level
    two = await add_folder(app, project_id, "two")
    await add_folder(app, project_id, "inner", parent=two)
    before = await snapshot(app)
    refused = await move(client, project_id, [one, two], parent)
    assert refused.status_code == 422
    detail = refused.json()["detail"]
    assert (detail["error"], detail["id"], detail["max"]) == ("too_deep", two, filestore.DEPTH_MAX)
    assert await snapshot(app) == before
    assert moved(await move(client, project_id, [one], parent)) == counts(moved=1)
    assert len(await filestore_path(app, project_id, one)) == filestore.DEPTH_MAX


async def filestore_path(app: FastAPI, project_id: str, folder_id: str) -> list[dict[str, str]]:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        return await filestore.folder_path(db, project_id, folder_id)
    finally:
        await db.close()


# --- the 409 and its answers ------------------------------------------------------


async def clash_setup(client: httpx.AsyncClient, project_id: str) -> dict[str, str]:
    """``dest`` holding a.txt, docs/, notes, pics/ and ``src`` holding one of
    each clash kind plus a free name. Returns name → id."""
    ids: dict[str, str] = {}
    ids["dest"] = await folder(client, project_id, "dest")
    ids["src"] = await folder(client, project_id, "src")
    for where in ("dest", "src"):
        at = ids[where]
        ids[f"{where}/a.txt"] = (
            await upload(client, project_id, where.encode(), "a.txt", folder_id=at)
        )["id"]
    ids["dest/docs"] = await folder(client, project_id, "docs", parent=ids["dest"])
    ids["src/docs"] = (
        await upload(client, project_id, b"file", "docs", folder_id=ids["src"])
    )["id"]
    ids["dest/notes"] = (
        await upload(client, project_id, b"file", "notes", folder_id=ids["dest"])
    )["id"]
    ids["src/notes"] = await folder(client, project_id, "notes", parent=ids["src"])
    ids["dest/pics"] = await folder(client, project_id, "Pics", parent=ids["dest"])
    ids["src/pics"] = await folder(client, project_id, "pics", parent=ids["src"])
    ids["src/pics/p.png"] = (
        await upload(client, project_id, b"png", "p.png", folder_id=ids["src/pics"])
    )["id"]
    ids["src/free.txt"] = (
        await upload(client, project_id, b"free", "free.txt", folder_id=ids["src"])
    )["id"]
    return ids


def sources(ids: dict[str, str]) -> list[str]:
    return [ids[f"src/{name}"] for name in ("a.txt", "docs", "notes", "pics", "free.txt")]


async def test_the_409_lists_every_clash_in_order_and_writes_nothing(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    ids = await clash_setup(client, project_id)
    listing = await client.get(
        f"/api/projects/{project_id}/folders/{ids['dest']}", headers=as_user("alice")
    )
    shown = {entry["id"]: entry for entry in listing.json()["entries"]}
    inside = await client.get(
        f"/api/projects/{project_id}/folders/{ids['src']}", headers=as_user("alice")
    )
    shown |= {entry["id"]: entry for entry in inside.json()["entries"]}
    before = await snapshot(app)
    # The write lock is free by the time the body's entries are read.
    real_entries_out = filestore.entries_out
    lock_free: list[bool] = []

    async def probing(db: Any, rows: Any) -> Any:
        probe = sqlite3.connect(db_path(app.state.settings.data_dir), timeout=0)
        try:
            probe.execute("BEGIN IMMEDIATE")
            probe.rollback()
            lock_free.append(True)
        except sqlite3.OperationalError:
            lock_free.append(False)
        finally:
            probe.close()
        return await real_entries_out(db, rows)

    monkeypatch.setattr(filestore, "entries_out", probing)
    detail = asked(await move(client, project_id, sources(ids), ids["dest"]))
    assert lock_free == [True]
    assert [(c["id"], c["clash"]) for c in detail["conflicts"]] == [
        (ids["src/notes"], "dir"),  # folders first, by name
        (ids["src/pics"], "merge"),
        (ids["src/a.txt"], "file"),
        (ids["src/docs"], "folder"),
    ]
    for conflict, there in zip(
        detail["conflicts"], ("dest/notes", "dest/pics", "dest/a.txt", "dest/docs"), strict=True
    ):
        assert conflict["source"] == shown[conflict["id"]]
        assert conflict["existing"] == shown[ids[there]]
        assert conflict["path"] == [{"id": ids["dest"], "name": "dest"}]
    assert detail["counts"] == {"file": 1, "folder": 1, "dir": 1, "merge": 1}
    assert await snapshot(app) == before  # free.txt did not move either
    # Into the root the path is empty; the list stops at BATCH_MAX, the counts don't.
    await upload(client, project_id, b"root", "free.txt")
    monkeypatch.setattr(filestore, "BATCH_MAX", 1)
    detail = asked(await move(client, project_id, [ids["src/free.txt"], ids["src/a.txt"]], None))
    assert [(c["id"], c["path"]) for c in detail["conflicts"]] == [(ids["src/free.txt"], [])]
    assert detail["counts"] == {"file": 1, "folder": 0, "dir": 0, "merge": 0}
    await execute(app, "DELETE FROM project_entries WHERE parent_id IS NULL AND name = 'free.txt'")
    monkeypatch.setattr(filestore, "BATCH_MAX", 3)
    detail = asked(await move(client, project_id, sources(ids), ids["dest"]))
    assert [(c["id"], c["clash"]) for c in detail["conflicts"]] == [
        (ids["src/notes"], "dir"),
        (ids["src/pics"], "merge"),
        (ids["src/a.txt"], "file"),
    ]
    assert sum(detail["counts"].values()) == 4


async def test_decisions_and_standing_choices_per_kind(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    ids = await clash_setup(client, project_id)
    dest = ids["dest"]
    every = {"file": "keep_both", "folder": "keep_both", "dir": "keep_both"}
    detail = asked(await move(client, project_id, sources(ids), dest, on_conflict=every))
    assert [c["id"] for c in detail["conflicts"]] == [ids["src/pics"]]  # merge is its own
    assert detail["counts"] == {"file": 0, "folder": 0, "dir": 0, "merge": 1}
    detail = asked(await move(client, project_id, sources(ids), dest, {"merge": "merge"}))
    assert detail["counts"] == {"file": 1, "folder": 1, "dir": 1, "merge": 0}
    # A decision that doesn't fit its clash, or names no clash, is not used.
    decisions = {
        ids["src/a.txt"]: "merge",
        ids["src/docs"]: "skip",
        ids["src/notes"]: "keep_both",
        ids["src/pics"]: "merge",
        ids["src/free.txt"]: "skip",
        ids["dest"]: "merge",
        "not an id": "skip",
    }
    detail = asked(await move(client, project_id, sources(ids), dest, decisions=decisions))
    assert [(c["id"], c["clash"]) for c in detail["conflicts"]] == [(ids["src/a.txt"], "file")]
    # A standing choice settles what the decisions leave.
    result = moved(
        await move(
            client, project_id, sources(ids), dest, {"file": "keep_both"}, decisions=decisions
        )
    )
    assert result == counts(moved=3, merged=1, kept_both=2, skipped=1)
    names = await children(app, project_id, dest)
    assert set(names) == {"a.txt", "a (2).txt", "docs", "notes", "notes (2)", "Pics", "free.txt"}
    assert names["a (2).txt"] == ids["src/a.txt"] and names["notes (2)"] == ids["src/notes"]
    assert await place(app, ids["src/pics/p.png"]) == (ids["dest/pics"], "p.png")
    assert await place(app, ids["src/pics"]) is None  # emptied by the merge
    assert await children(app, project_id, ids["src"]) == {"docs": ids["src/docs"]}  # skipped
    await assert_consistent(app)


async def test_a_clash_s_own_decision_beats_the_standing_choice(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    ids = await clash_setup(client, project_id)
    standing = {"file": "skip", "folder": "skip", "dir": "skip", "merge": "merge"}
    decisions = {ids["src/pics"]: "skip", ids["src/a.txt"]: "keep_both"}
    result = moved(await move(client, project_id, sources(ids), ids["dest"], standing, decisions))
    assert result == counts(moved=2, kept_both=1, skipped=3)
    assert await place(app, ids["src/a.txt"]) == (ids["dest"], "a (2).txt")
    assert await place(app, ids["src/pics"]) == (ids["src"], "pics")
    assert await place(app, ids["src/pics/p.png"]) == (ids["src/pics"], "p.png")
    await assert_consistent(app)


async def test_each_send_is_planned_afresh(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    dest = await folder(client, project_id, "dest")
    src = await folder(client, project_id, "src")
    a = await upload(client, project_id, b"a", "a.txt", folder_id=src)
    b = await upload(client, project_id, b"b", "b.txt", folder_id=src)
    await upload(client, project_id, b"there", "a.txt", folder_id=dest)
    first = asked(await move(client, project_id, [a["id"], b["id"]], dest))
    assert [c["id"] for c in first["conflicts"]] == [a["id"]]
    meanwhile = await upload(client, project_id, b"new", "B.TXT", folder_id=dest)
    answers = {a["id"]: "keep_both"}
    again = asked(await move(client, project_id, [a["id"], b["id"]], dest, decisions=answers))
    assert [c["id"] for c in again["conflicts"]] == [b["id"]]
    assert again["conflicts"][0]["existing"]["id"] == meanwhile["id"]
    await delete(client, f"/api/projects/{project_id}/entries/{meanwhile['id']}")
    result = moved(await move(client, project_id, [a["id"], b["id"]], dest, decisions=answers))
    assert result == counts(moved=2, kept_both=1)
    assert set(await children(app, project_id, dest)) == {"a.txt", "a (2).txt", "b.txt"}


# --- keep both --------------------------------------------------------------------


async def test_keep_both_picks_names_against_every_landing(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    dest = await folder(client, project_id, "dest")
    src = await folder(client, project_id, "src")
    await upload(client, project_id, b"x", "a.txt", folder_id=dest)
    kept = await upload(client, project_id, b"a", "a.txt", folder_id=src)
    lands = await upload(client, project_id, b"b", "a (2).txt", folder_id=src)
    # Two names that differ only past the part a copy's name keeps.
    stem = "s" * 247
    long_names = [f"{stem}AAAA.txt", f"{stem}BBBB.txt"]
    longs = []
    for name in long_names:
        await upload(client, project_id, b"there", name, folder_id=dest)
        longs.append((await upload(client, project_id, name.encode(), name, folder_id=src))["id"])
    ids = [kept["id"], lands["id"], *longs]
    result = moved(await move(client, project_id, ids, dest, {"file": "keep_both"}))
    assert result == counts(moved=4, kept_both=3)
    assert await place(app, lands["id"]) == (dest, "a (2).txt")
    assert await place(app, kept["id"]) == (dest, "a (3).txt")
    assert {(await place(app, entry_id))[1] for entry_id in longs} == {
        f"{stem} (2).txt",
        f"{stem} (3).txt",
    }


async def test_no_free_name_refuses_the_move(app: FastAPI, client: httpx.AsyncClient) -> None:
    project_id = await new_project(client)
    dest = await add_folder(app, project_id, "dest")
    await add_folders(app, project_id, ["a"] + [f"a ({n})" for n in range(2, 1000)], parent=dest)
    mover = await add_folder(app, project_id, "a")
    before = await snapshot(app)
    response = await move(client, project_id, [mover], dest, {"merge": "keep_both"})
    assert response.status_code == 422
    assert (response.json()["detail"]["error"], response.json()["detail"]["reason"]) == (
        "invalid_name",
        "no_free_name",
    )
    assert await snapshot(app) == before


# --- merge ------------------------------------------------------------------------


async def test_merge_is_asked_and_recurses_one_answer_at_a_time(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    dest = await folder(client, project_id, "dest")
    there = await folder(client, project_id, "Docs", parent=dest)
    await upload(client, project_id, b"old a", "a.txt", folder_id=there)
    there_sub = await folder(client, project_id, "sub", parent=there)
    await upload(client, project_id, b"old x", "x.txt", folder_id=there_sub)
    src = await folder(client, project_id, "src")
    docs = await folder(client, project_id, "docs", parent=src)
    a = await upload(client, project_id, b"new a", "a.txt", folder_id=docs)
    sub = await folder(client, project_id, "sub", parent=docs)
    x = await upload(client, project_id, b"new x", "x.txt", folder_id=sub)
    y = await upload(client, project_id, b"y", "y.txt", folder_id=sub)
    new = await upload(client, project_id, b"n", "new.txt", folder_id=docs)
    deep = await folder(client, project_id, "deep", parent=docs)
    deep_file = await upload(client, project_id, b"d", "d.txt", folder_id=deep)
    stamp = dict(await query(app, "SELECT id, updated_at FROM project_entries"))

    first = asked(await move(client, project_id, [docs], dest))
    assert [(c["id"], c["clash"]) for c in first["conflicts"]] == [(docs, "merge")]
    answers = {docs: "merge"}
    second = asked(await move(client, project_id, [docs], dest, decisions=answers))
    level_one = [{"id": dest, "name": "dest"}, {"id": there, "name": "Docs"}]
    assert [(c["id"], c["clash"], c["path"]) for c in second["conflicts"]] == [
        (sub, "merge", level_one),  # x.txt inside it is not known yet
        (a["id"], "file", level_one),
    ]
    answers |= {sub: "merge", a["id"]: "skip"}
    third = asked(await move(client, project_id, [docs], dest, decisions=answers))
    assert [(c["id"], c["path"]) for c in third["conflicts"]] == [
        (x["id"], [*level_one, {"id": there_sub, "name": "sub"}])
    ]
    assert third["counts"] == {"file": 1, "folder": 0, "dir": 0, "merge": 0}
    answers[x["id"]] = "keep_both"
    result = moved(await move(client, project_id, [docs], dest, decisions=answers))
    assert result == counts(merged=1, kept_both=1, skipped=1)
    # The folder there keeps its id and spelling, and was not bumped.
    assert await place(app, there) == (dest, "Docs")
    after = dict(await query(app, "SELECT id, updated_at FROM project_entries"))
    assert after[there] == stamp[there] and after[there_sub] == stamp[there_sub]
    assert set(await children(app, project_id, there)) == {"a.txt", "sub", "new.txt", "deep"}
    assert await place(app, new["id"]) == (there, "new.txt")
    assert await place(app, deep) == (there, "deep")
    assert await place(app, deep_file["id"]) == (deep, "d.txt")
    assert await place(app, x["id"]) == (there_sub, "x (2).txt")
    assert await place(app, y["id"]) == (there_sub, "y.txt")
    # The emptied sub is gone; docs stays where it was, holding the skipped a.txt.
    assert await place(app, sub) is None
    assert await children(app, project_id, docs) == {"a.txt": a["id"]}
    assert await place(app, docs) == (src, "docs")
    await assert_consistent(app)


async def test_a_merge_counts_only_when_it_changed_something(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    dest = await folder(client, project_id, "dest")
    there = await folder(client, project_id, "docs", parent=dest)
    await upload(client, project_id, b"old", "x.txt", folder_id=there)
    src = await folder(client, project_id, "src")
    docs = await folder(client, project_id, "docs", parent=src)
    x = await upload(client, project_id, b"new", "x.txt", folder_id=docs)
    await count_bumps(app)
    before = await snapshot(app)
    # Every clash inside skipped: nothing written, so nothing merged.
    answers = {docs: "merge", x["id"]: "skip"}
    result = moved(await move(client, project_id, [docs], dest, decisions=answers))
    assert result == counts(skipped=1)
    assert await snapshot(app) == before
    assert await bumps(app) == 0
    # Only an emptied folder inside it deleted: that is a change.
    await folder(client, project_id, "sub", parent=there)
    sub = await folder(client, project_id, "sub", parent=docs)
    await bumps(app)
    result = moved(await move(client, project_id, [docs], dest, {"merge": "merge"}, answers))
    assert result == counts(merged=1, skipped=1)
    assert await place(app, sub) is None
    assert await children(app, project_id, docs) == {"x.txt": x["id"]}
    assert await bumps(app) == 1
    # An empty folder merged: no row moves, but it is deleted.
    empty = await folder(client, project_id, "empty", parent=src)
    await folder(client, project_id, "empty", parent=dest)
    await bumps(app)
    result = moved(await move(client, project_id, [empty], dest, decisions={empty: "merge"}))
    assert result == counts(merged=1)
    assert await place(app, empty) is None
    assert await bumps(app) == 1
    # A row landed while the skipped x.txt keeps the folder: a change too.
    y = await upload(client, project_id, b"why", "y.txt", folder_id=docs)
    await bumps(app)
    result = moved(await move(client, project_id, [docs], dest, decisions=answers))
    assert result == counts(merged=1, skipped=1)
    assert await place(app, y["id"]) == (there, "y.txt")
    assert await children(app, project_id, docs) == {"x.txt": x["id"]}
    assert await bumps(app) == 1
    await assert_consistent(app)


async def test_a_full_merge_deletes_every_emptied_folder_deepest_first(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    there = await folder(client, project_id, "docs")
    there_inner = await folder(client, project_id, "inner", parent=there)
    src = await folder(client, project_id, "src")
    docs = await folder(client, project_id, "docs", parent=src)
    inner = await folder(client, project_id, "inner", parent=docs)
    innermost = await folder(client, project_id, "innermost", parent=inner)
    leaf = await upload(client, project_id, b"leaf", "leaf.txt", folder_id=innermost)
    result = moved(await move(client, project_id, [docs], None, {"merge": "merge"}))
    assert result == counts(merged=1)
    assert await place(app, innermost) == (there_inner, "innermost")
    assert await place(app, leaf["id"]) == (innermost, "leaf.txt")
    assert await place(app, docs) is None and await place(app, inner) is None
    assert await children(app, project_id, src) == {}
    await assert_consistent(app)


async def test_merging_into_a_folder_that_is_itself_merged_away_loses_nothing(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """docs/docs moved up into the root, where docs is its own parent: its
    docs/ merges into docs/docs — the very folder being merged away — which
    therefore keeps what it was given instead of being deleted with it."""
    project_id = await new_project(client)
    top = await folder(client, project_id, "docs")
    middle = await folder(client, project_id, "docs", parent=top)
    bottom = await folder(client, project_id, "docs", parent=middle)
    a = await upload(client, project_id, b"a", "a.txt", folder_id=middle)
    x = await upload(client, project_id, b"x", "x.txt", folder_id=bottom)
    files = await query(app, "SELECT id FROM project_entries WHERE kind = 'file' ORDER BY id")
    result = moved(await move(client, project_id, [middle], None, {"merge": "merge"}))
    assert result == counts(merged=1)
    assert await place(app, a["id"]) == (top, "a.txt")
    assert await place(app, x["id"]) == (middle, "x.txt")
    assert await place(app, middle) == (top, "docs")
    assert await place(app, bottom) is None
    assert await query(app, "SELECT id FROM project_entries WHERE kind = 'file' ORDER BY id") == (
        files
    )
    await assert_consistent(app)


async def test_one_request_mixing_merge_and_keep_both_lands_row_by_row(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """The folder merged into holds a file that is itself moving out; the
    merged folder's file of that name still counts as a clash there (a row
    moving away frees nothing), so no write ever meets a name still held."""
    project_id = await new_project(client)
    there = await folder(client, project_id, "docs")
    leaving = await upload(client, project_id, b"leaving", "a.txt", folder_id=there)
    await upload(client, project_id, b"root b", "b.txt")
    src = await folder(client, project_id, "src")
    docs = await folder(client, project_id, "docs", parent=src)
    a = await upload(client, project_id, b"merged a", "a.txt", folder_id=docs)
    b = await upload(client, project_id, b"src b", "b.txt", folder_id=src)
    ids = [docs, leaving["id"], b["id"]]
    result = moved(
        await move(client, project_id, ids, None, {"merge": "merge", "file": "keep_both"})
    )
    assert result == counts(moved=2, merged=1, kept_both=2)
    assert await place(app, leaving["id"]) == (None, "a.txt")
    assert await place(app, a["id"]) == (there, "a (2).txt")
    assert await place(app, b["id"]) == (None, "b (2).txt")
    assert await place(app, docs) is None
    await assert_consistent(app)


# --- activity and limits ------------------------------------------------------------


async def test_activity_is_bumped_once_and_only_when_something_changed(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    ids = await clash_setup(client, project_id)
    await count_bumps(app)
    skip_all = dict.fromkeys(("file", "folder", "dir", "merge"), "skip")
    clashing = [ids["src/a.txt"], ids["src/docs"], ids["src/notes"], ids["src/pics"]]
    assert moved(await move(client, project_id, clashing, ids["dest"], skip_all)) == counts(
        skipped=4
    )
    asked(await move(client, project_id, clashing, ids["dest"]))
    assert moved(await move(client, project_id, [ids["dest/a.txt"]], ids["dest"])) == counts(
        unchanged=1
    )
    assert await bumps(app) == 0
    everything = sources(ids)
    assert moved(await move(client, project_id, everything, ids["dest"], every_choice()))
    assert await bumps(app) == 1


def every_choice() -> dict[str, str]:
    return {"file": "keep_both", "folder": "keep_both", "dir": "keep_both", "merge": "merge"}


async def test_moving_and_deleting_pass_over_the_quota_and_the_disk_floor(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    dest = await folder(client, project_id, "dest")
    big = await upload(client, project_id, b"b" * (2 * MIB), "big.bin")
    await upload(client, project_id, b"c" * (2 * MIB), "big.bin", on_conflict="replace")
    small = await upload(client, project_id, b"small", "small.txt")
    await put_limits(client, project_quota_mb=1, min_free_disk_mb=4096)
    disk(monkeypatch, 4096 * MIB - 1)
    assert (await put_file(client, project_id, b"x", "new.txt")).status_code == 507  # the control
    assert moved(await move(client, project_id, [big["id"]], dest)) == counts(moved=1)
    versions = f"/api/projects/{project_id}/files/{big['id']}/versions"
    latest = (await client.get(versions, headers=as_user("alice"))).json()["versions"][0]["id"]
    older = await delete(client, f"{versions}?older_than={latest}")
    assert (older.status_code, older.json()) == (200, {"removed": 1})
    deleted = await client.post(
        f"/api/projects/{project_id}/entries/delete",
        json={"ids": [small["id"]]},
        headers=as_user("alice"),
    )
    assert (deleted.status_code, deleted.json()) == (200, {"deleted": 1, "gone": 0})


async def test_the_largest_legal_body_fits_under_the_default_cap(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    dest = await add_folder(app, project_id, "dest")
    top = filestore.ENTRIES_PER_PROJECT_MAX
    movers = await add_folders(app, project_id, [f"folder {n:04d}" for n in range(top - 1)])
    body = {
        "ids": [*movers, filestore.new_id()],
        "to": dest,
        "on_conflict": every_choice(),
        "decisions": {filestore.new_id(): "keep_both" for _ in range(filestore.BATCH_MAX)},
    }
    content = json.dumps(body).encode()
    assert 190_000 < len(content) <= app.state.settings.max_body_kb * 1024
    response = await client.post(
        f"/api/projects/{project_id}/entries/move",
        content=content,
        headers=as_user("alice") | {"Content-Type": "application/json"},
    )
    assert moved(response) == counts(moved=top - 1, gone=1)
    assert len(await children(app, project_id, dest)) == top - 1


# --- the name-index backstop --------------------------------------------------------


async def test_a_name_index_refusal_is_rolled_back_and_planned_once_more(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    dest = await folder(client, project_id, "dest")
    await upload(client, project_id, b"t", "taken.txt", folder_id=dest)
    first = await upload(client, project_id, b"1", "one.txt")
    second = await upload(client, project_id, b"2", "two.txt")
    plans: list[int] = []
    always = False

    class Colliding(files_routes._MovePlan):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args)
            if not plans or always:  # the last row lands on a name still held
                parent, _, _, entry_id = self.updates[-1]
                self.updates[-1] = (parent, "taken.txt", "taken.txt", entry_id)
            plans.append(len(self.updates))

    monkeypatch.setattr(files_routes, "_MovePlan", Colliding)
    result = moved(await move(client, project_id, [first["id"], second["id"]], dest))
    assert (result, plans) == (counts(moved=2), [2, 2])
    assert set(await children(app, project_id, dest)) == {"taken.txt", "one.txt", "two.txt"}
    await move(client, project_id, [first["id"], second["id"]], None)
    before = await snapshot(app)
    always = True
    with pytest.raises(files_routes._NameTaken):
        await move(client, project_id, [first["id"], second["id"]], dest)
    snap = await snapshot(app)
    assert snap[0] == before[0]  # the first row's update was rolled back too


async def test_a_folder_is_never_deleted_with_anything_in_it(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The emptied folders are re-checked in the database: one the plan got
    wrong would stay, with what it holds."""
    project_id = await new_project(client)
    dest = await folder(client, project_id, "dest")
    keep = await folder(client, project_id, "keep")
    held = await upload(client, project_id, b"held", "held.txt", folder_id=keep)
    loose = await upload(client, project_id, b"loose", "loose.txt")

    class Wrong(files_routes._MovePlan):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args)
            self.emptied.append(keep)

    monkeypatch.setattr(files_routes, "_MovePlan", Wrong)
    assert moved(await move(client, project_id, [loose["id"]], dest)) == counts(moved=1)
    assert await place(app, keep) == (None, "keep")
    assert await place(app, held["id"]) == (keep, "held.txt")
    await assert_consistent(app)
