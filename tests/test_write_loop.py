"""The write tools inside a send's tool loop (the in-process fake upstream):
a step's writes commit with it, each version with its provenance and the
turn's base; writes in a step chain; other calls after a write are
deferred and never counted by the guard; the belt re-checks each write
against the latest (a moved base, a type change, a renamed folder, the
quota, the caps, the disk); the change budget, mirroring the picture
budget; usage missing; a cancel between a blob and its commit; the blobs a
step placed released whatever became of its results; the events, the
detail and the buffered rows."""

import asyncio
import json
import logging
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import as_admin
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_files_upload import execute, put_file, query
from test_revert import content
from test_tool_loop import (
    ALICE,
    PLAN,
    answer,
    bodies,
    call,
    draft_of,
    project_chat,
    rows,
    send,
    sse,
    step,
    wait_until,
)

from bungalow import filestore, tools, turnrun, turns
from bungalow.db import connect, db_path
from bungalow.streamhub import hub


@pytest.fixture
def spy_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The names of the calls ``tools.run_call`` actually ran."""
    ran: list[str] = []
    real = tools.run_call

    async def spy(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        ran.append(step_call.name)
        return await real(ctx, step_call, **kwargs)

    monkeypatch.setattr(tools, "run_call", spy)
    return ran


async def file_of(app: FastAPI, name: str) -> str:
    found = await query(
        app, "SELECT id FROM project_entries WHERE name = ? AND kind = 'file'", name
    )
    assert len(found) == 1, found
    return found[0][0]


async def versions(app: FastAPI, entry_id: str) -> list[dict[str, Any]]:
    columns = (
        "id, number, action, conversation_id, turn_id, message_id, parent_version_id,"
        " turn_base_version_id, undone_at, reader, text_encoding, restored_from"
    )
    found = await query(
        app,
        f"SELECT {columns} FROM project_file_versions WHERE entry_id = ? ORDER BY number",
        entry_id,
    )
    keys = [column.strip() for column in columns.split(",")]
    return [dict(zip(keys, row, strict=True)) for row in found]


def tool_rows(stored: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in stored if row["role"] == "tool"]


def blobs_on_disk(app: FastAPI) -> set[str]:
    root = app.state.settings.data_dir / filestore.STORE_DIR / "blobs"
    return {path.name for path in root.glob("*/*")} if root.exists() else set()


async def blob_rows(app: FastAPI) -> set[str]:
    return {row[0] for row in await query(app, "SELECT id FROM file_blobs")}


async def replace(
    app: FastAPI, client: httpx.AsyncClient, project_id: str, data: bytes, path: str
) -> None:
    """The user's upload over ``path`` (Replace), as from another tab."""
    *parents, name = path.split("/")
    folder_id = None
    for parent in parents:
        found = await query(
            app,
            "SELECT id FROM project_entries WHERE project_id = ? AND name = ? AND kind = 'folder'"
            " AND parent_id IS ?",
            project_id,
            parent,
            folder_id,
        )
        folder_id = found[0][0]
    response = await put_file(
        client, project_id, data, name, folder_id=folder_id, on_conflict="replace"
    )
    assert response.status_code in (200, 201), response.text


def after_runner(
    monkeypatch: pytest.MonkeyPatch,
    action: Any,
    *,
    calls: tuple[str, ...] = (),
    at: int | None = None,
) -> None:
    """Run ``action()`` after a call's runner returns, before its step
    commits — what a user does in another tab while a reply runs: after
    each call named in ``calls`` (every call when empty), or only after the
    ``at``-th call run (1-based)."""
    real = tools.run_call
    ran = [0]

    async def wrapped(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        result = await real(ctx, step_call, **kwargs)
        ran[0] += 1
        if (at is None or ran[0] == at) and (not calls or step_call.name in calls):
            await action()
        return result

    monkeypatch.setattr(tools, "run_call", wrapped)


def watch_steps(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """As each step returns: whether it was the kept end, and the turn's
    change flags."""
    seen: list[dict[str, Any]] = []
    real = turnrun._run_step

    async def watched(*args: Any, **kwargs: Any) -> None:
        await real(*args, **kwargs)
        turn = args[3]
        seen.append(
            {
                "kept": kwargs.get("ends_kept", False),
                "exhausted": turn.changes_exhausted,
                "told": turn.changes_told,
            }
        )

    monkeypatch.setattr(turnrun, "_run_step", watched)
    return seen


def watch_commits(
    monkeypatch: pytest.MonkeyPatch, app: FastAPI, conversation_id: str
) -> list[tuple[int, bool]]:
    """After every commit, on a connection of its own: the conversation's
    tool rows, and whether a sweep would take a turn of it for unfinished."""
    seen: list[tuple[int, bool]] = []
    real = aiosqlite.Connection.commit

    async def watched(self: aiosqlite.Connection) -> None:
        await real(self)
        conn = await connect(db_path(app.state.settings.data_dir))
        try:
            cursor = await conn.execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id = ? AND role = 'tool'",
                (conversation_id,),
            )
            (count,) = await cursor.fetchone()
            unfinished = await turns.unfinished_turns(conn, [conversation_id])
        finally:
            await conn.close()
        seen.append((count, bool(unfinished)))

    monkeypatch.setattr(aiosqlite.Connection, "commit", watched)
    return seen


# --- a write commits with its step --------------------------------------------------


async def test_an_edit_commits_with_its_step_and_records_where_it_came_from(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    fake_openai.strict_replay = True
    step(
        fake_openai,
        call(
            "edit_file",
            {"path": "notes/plan.md", "old_text": "plan line 1\n", "new_text": "PLAN LINE 1\n"},
            call_id="e1",
        ),
    )
    answer(fake_openai, "done")
    response = await send(client, conversation_id, "fix line one")
    assert response.status_code == 201, response.text
    body = response.json()
    stored = await rows(app, conversation_id)
    (tool,) = tool_rows(stored)
    assert tool["tool_status"] == "ok"
    assert tool["tool_summary"] == "Edited notes/plan.md (+1 −1) → version 2"
    assert tool["content"] == (
        "Edited notes/plan.md (version 2): 1 replacement, 1 line added, 1 removed."
    )
    plan = await file_of(app, "plan.md")
    first, second = await versions(app, plan)
    assert (second["number"], second["action"], second["reader"]) == (2, "edited", "text")
    assert second["conversation_id"] == conversation_id
    assert second["turn_id"] == body["turn_id"]
    assert second["message_id"] == tool["id"]
    assert second["parent_version_id"] == second["turn_base_version_id"] == first["id"]
    assert second["undone_at"] is None
    assert await content(app, plan) == PLAN.replace("plan line 1\n", "PLAN LINE 1\n").encode()
    # The buffered rows and the detail carry the version, never the content.
    change = {
        "file_id": plan,
        "path": "notes/plan.md",
        "version_id": second["id"],
        "number": 2,
        "parent_version_id": first["id"],
        "turn_base_version_id": first["id"],
        "action": "edited",
        "latest_number": 2,
        "gone": False,
        "version_gone": False,
        "undone": False,
    }
    wired = next(m for m in body["step_messages"] if m["role"] == "tool")
    assert wired["change"] == change
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    assert next(m for m in detail["messages"] if m["role"] == "tool")["change"] == change
    assert all(m.get("change") is None for m in detail["messages"] if m["role"] != "tool")
    # A later change moves the chip's latest, not the version it wrote.
    await replace(app, client, detail["project"]["id"], b"theirs\n", "notes/plan.md")
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    moved = next(m for m in detail["messages"] if m["role"] == "tool")["change"]
    assert (moved["number"], moved["latest_number"]) == (2, 3)
    assert app.state.store_live == set()
    assert not list((app.state.settings.data_dir / filestore.STORE_DIR / "incoming").glob("*"))


async def test_a_new_file_and_its_folders_record_the_turn_that_made_them(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    step(fake_openai, call("write_file", {"path": "drafts/2026/idea.md", "content": "an idea\n"}))
    answer(fake_openai)
    response = await send(client, conversation_id, "write it down")
    assert response.status_code == 201, response.text
    turn_id = response.json()["turn_id"]
    (tool,) = tool_rows(await rows(app, conversation_id))
    assert tool["content"] == (
        "Created drafts/2026/idea.md (version 1, 1 line, 8 B). Created the folders drafts/ and"
        " drafts/2026/."
    )
    assert tool["tool_summary"] == "Created drafts/2026/idea.md"
    made = await query(
        app,
        "SELECT name, kind, created_turn_id, created_parent_id IS parent_id, created_name = name"
        " FROM project_entries WHERE created_turn_id IS NOT NULL ORDER BY created_at, rowid",
    )
    assert made == [
        ("drafts", "folder", turn_id, 1, 1),
        ("2026", "folder", turn_id, 1, 1),
        ("idea.md", "file", turn_id, 1, 1),
    ]
    (version,) = await versions(app, await file_of(app, "idea.md"))
    assert (version["action"], version["parent_version_id"], version["turn_base_version_id"]) == (
        "created",
        None,
        None,
    )


async def test_two_edits_of_one_file_in_one_step_land_as_two_versions(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    step(
        fake_openai,
        call("edit_file", {"path": "notes/plan.md", "old_text": "line 1\n", "new_text": "one\n"}),
        call(
            "edit_file",
            {"path": "notes/plan.md", "old_text": "line 2\n", "new_text": "two\n"},
            index=1,
        ),
    )
    answer(fake_openai)
    assert (await send(client, conversation_id)).status_code == 201
    first, second = tool_rows(await rows(app, conversation_id))
    assert first["tool_summary"].endswith("→ version 2")
    assert second["tool_summary"].endswith("→ version 3")
    plan = await file_of(app, "plan.md")
    v1, v2, v3 = await versions(app, plan)
    assert v3["parent_version_id"] == v2["id"] and v2["parent_version_id"] == v1["id"]
    assert v2["turn_base_version_id"] == v3["turn_base_version_id"] == v1["id"]
    assert (await content(app, plan)).startswith(b"plan one\nplan two\nplan line 3\n")


async def test_the_turn_base_is_the_first_writes_parent_across_steps(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    step(fake_openai, call("append_file", {"path": "notes/plan.md", "text": "a\n"}))
    step(fake_openai, call("append_file", {"path": "notes/plan.md", "text": "b\n"}))
    step(fake_openai, call("write_file", {"path": "notes/plan.md", "content": "c\n"}))
    answer(fake_openai)
    assert (await send(client, conversation_id)).status_code == 201
    v1, v2, v3, v4 = await versions(app, await file_of(app, "plan.md"))
    assert [v["action"] for v in (v2, v3, v4)] == ["appended", "appended", "written"]
    assert {v["turn_base_version_id"] for v in (v2, v3, v4)} == {v1["id"]}
    assert [v["parent_version_id"] for v in (v2, v3, v4)] == [v1["id"], v2["id"], v3["id"]]
    appended = tool_rows(await rows(app, conversation_id))[0]["content"]
    assert appended == "Appended 1 line to notes/plan.md (version 2, 41 lines)."


async def test_a_buffered_sends_changes_say_what_the_detail_says(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    step(fake_openai, call("append_file", {"path": "notes/plan.md", "text": "one\n"}))
    step(fake_openai, call("append_file", {"path": "notes/plan.md", "text": "two\n"}, call_id="a2"))
    answer(fake_openai, "twice")
    response = await send(client, conversation_id, "append twice")
    assert response.status_code == 201, response.text

    def changes(messages: list[dict[str, Any]]) -> list[tuple[int, int]]:
        return [
            (m["change"]["number"], m["change"]["latest_number"])
            for m in messages
            if m.get("change")
        ]

    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    assert changes(response.json()["step_messages"]) == changes(detail["messages"]) == [
        (2, 3),
        (3, 3),
    ]


async def test_a_text_that_looks_like_a_pdf_is_stored_as_text(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    step(fake_openai, call("write_file", {"path": "x.txt", "content": "%PDF-1.4\nnot a pdf\n"}))
    answer(fake_openai)
    assert (await send(client, conversation_id)).status_code == 201
    (version,) = await versions(app, await file_of(app, "x.txt"))
    assert (version["reader"], version["text_encoding"]) == ("text", "utf-8")


# --- deferral, the guard -----------------------------------------------------------------


async def test_a_call_after_a_write_in_the_same_step_is_deferred(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, spy_calls: list[str]
) -> None:
    _, conversation_id = await project_chat(app, client)
    fake_openai.strict_replay = True
    step(
        fake_openai,
        call("read_file", {"path": "notes/plan.md"}, index=0, call_id="r0"),
        call("write_file", {"path": "a.md", "content": "x\n"}, index=1, call_id="w1"),
        call("read_file", {"path": "a.md"}, index=2, call_id="r1"),
        call("list_files", {}, index=3, call_id="l1"),
    )
    step(fake_openai, call("read_file", {"path": "a.md"}, call_id="r2"))
    answer(fake_openai)
    response = await send(client, conversation_id, stream=True)
    events = sse(response)
    assert events[-1]["type"] == "done"
    assert spy_calls == ["read_file", "write_file", "read_file"]
    results = tool_rows(await rows(app, conversation_id))
    assert [row["tool_status"] for row in results] == ["ok", "ok", "deferred", "deferred", "ok"]
    assert results[2]["content"] == tools.DEFERRED_TEXT
    assert results[2]["tool_summary"] == "Not run yet: runs in the next step"
    deferred = [e for e in events if e["type"] == "tool_result" and e.get("deferred")]
    assert [e["call_id"] for e in deferred] == ["r1", "l1"]
    assert all(e["ok"] is False and "change" not in e for e in deferred)
    assert "a.md, version 1" in results[4]["content"]


async def test_a_deferred_call_repeated_is_not_the_same_call_again(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    for n in range(4):
        step(
            fake_openai,
            call("append_file", {"path": "log.md", "text": f"{n}\n"}, index=0),
            call("read_file", {"path": "log.md"}, index=1),
        )
    answer(fake_openai, "logged")
    response = await send(client, conversation_id)
    assert response.status_code == 201, response.text
    statuses = [row["tool_status"] for row in tool_rows(await rows(app, conversation_id))]
    assert statuses == ["ok", "deferred"] * 4


async def test_identical_reads_that_keep_running_behind_failing_writes_trip_the_guard(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, spy_calls: list[str]
) -> None:
    _, conversation_id = await project_chat(app, client)
    for n in range(3):
        step(
            fake_openai,
            call("write_file", {"path": f"../x{n}.md", "content": "x"}, index=0, call_id=f"w{n}"),
            call("read_file", {"path": "notes/plan.md"}, index=1, call_id=f"r{n}"),
        )
    answer(fake_openai, "never reached")
    events = sse(await send(client, conversation_id, "loop", stream=True))
    end = events[-1]
    assert (end["type"], end["error"]) == ("error", "loop_guard"), end
    assert end["detail"].startswith("Stopped: the model repeated the same file call 3 times.")
    # The third identical read ended the turn before anything in its step ran.
    assert spy_calls == ["write_file", "read_file"] * 2
    # The second said so: a third ends the reply.
    third_request = bodies(fake_openai)[2]["messages"]
    (second_read,) = [m for m in third_request if m.get("tool_call_id") == "r1"]
    assert second_read["content"].endswith(tools.REPEAT_MARKER_WRITES)


async def test_an_identical_edit_retried_after_changed_doesnt_trip_the_guard(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, conversation_id = await project_chat(app, client)
    edit = {"path": "notes/plan.md", "old_text": "plan line 1\n", "new_text": "first\n"}
    moves = iter(range(10))

    async def someone_else() -> None:
        theirs = PLAN.encode() + f"theirs {next(moves)}\n".encode()
        await replace(app, client, project_id, theirs, "notes/plan.md")

    after_runner(monkeypatch, someone_else, calls=("edit_file",))
    for n in range(3):
        step(fake_openai, call("edit_file", edit, call_id=f"e{n}"))
    answer(fake_openai, "gave up")
    response = await send(client, conversation_id, "edit", stream=True)
    events = sse(response)
    assert events[-1]["type"] == "done", events[-1]
    results = tool_rows(await rows(app, conversation_id))
    assert [row["tool_status"] for row in results] == ["error"] * 3
    assert results[0]["content"] == (
        "Error: notes/plan.md changed while this call ran (it is now version 2). Read it again,"
        " then call edit_file with old_text copied from the file as it is now."
    )


# --- the belt ---------------------------------------------------------------------------


async def test_a_moved_base_turns_an_edit_into_changed_and_a_chained_call_too(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, conversation_id = await project_chat(app, client)
    once = [True]

    async def someone_else() -> None:
        if once:
            once.clear()
            theirs = b"plan line 1\nplan line 2\ntheirs\n"
            await replace(app, client, project_id, theirs, "notes/plan.md")

    after_runner(monkeypatch, someone_else, calls=("edit_file",))
    step(
        fake_openai,
        call("edit_file", {"path": "notes/plan.md", "old_text": "line 1\n", "new_text": "1\n"}),
        call(
            "edit_file",
            {"path": "notes/plan.md", "old_text": "line 2\n", "new_text": "2\n"},
            index=1,
        ),
    )
    answer(fake_openai)
    assert (await send(client, conversation_id)).status_code == 201
    first, second = tool_rows(await rows(app, conversation_id))
    assert first["tool_status"] == second["tool_status"] == "error"
    assert "changed while this call ran (it is now version 2)" in first["content"]
    assert second["content"] == (
        "Error: notes/plan.md wasn't changed: the earlier call in this step it builds on wasn't"
        " saved. Read the file again, then try again."
    )
    plan = await file_of(app, "plan.md")
    assert [v["action"] for v in await versions(app, plan)] == ["uploaded", "replaced"]
    # Neither refused write left a blob behind.
    assert blobs_on_disk(app) == await blob_rows(app)
    assert app.state.store_live == set()


async def test_write_file_stacks_on_a_moved_text_base_but_never_on_another_type(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pdf_fixtures import simple_pdf

    bom = "\N{ZERO WIDTH NO-BREAK SPACE}"
    project_id, conversation_id = await project_chat(
        app,
        client,
        files={
            "a.md": b"one\n",
            "b.md": b"two\n",
            "c.md": b"three\n",
            "d.md": b"four\n",
            "e.md": f"{bom}five\n".encode("utf-16-le"),
        },
    )
    replacements = {
        "a.md": b"theirs\n",
        "b.md": simple_pdf(1),
        "c.md": f"{bom}utf-8 with a BOM now\n".encode(),
        "d.md": f"{bom}utf-16 now\n".encode("utf-16-le"),
        "e.md": f"{bom}big-endian now\n".encode("utf-16-be"),
    }

    async def someone_else() -> None:
        for name, data in replacements.items():
            await replace(app, client, project_id, data, name)

    # After the last runner: each read its file before any of these landed.
    after_runner(monkeypatch, someone_else, at=5)
    step(
        fake_openai,
        *(
            call("write_file", {"path": name, "content": "mine\n"}, index=n)
            for n, name in enumerate(("a.md", "b.md", "c.md", "d.md", "e.md"))
        ),
    )
    answer(fake_openai)
    assert (await send(client, conversation_id)).status_code == 201
    a, b, c, d, e = tool_rows(await rows(app, conversation_id))
    assert a["tool_status"] == "ok" and a["content"].startswith("Wrote a.md (version 3,")
    assert a["content"].endswith("; version 2 is in its history.")
    written = (await versions(app, await file_of(app, "a.md")))[-1]
    their = (await versions(app, await file_of(app, "a.md")))[1]
    assert written["parent_version_id"] == written["turn_base_version_id"] == their["id"]
    assert b["content"] == "Error: b.md is now a PDF; write to a new name instead."
    # Another encoding, or another byte order: never re-encoded under the lock.
    assert c["tool_status"] == "error" and "c.md changed while this call ran" in c["content"]
    assert d["tool_status"] == "error" and "d.md changed while this call ran" in d["content"]
    assert e["tool_status"] == "error" and "e.md changed while this call ran" in e["content"]


async def test_a_new_file_follows_its_folder_renamed_meanwhile_and_shares_a_new_one(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, conversation_id = await project_chat(app, client)
    notes = (
        await query(app, "SELECT id FROM project_entries WHERE name = 'notes'")
    )[0][0]

    async def rename() -> None:
        response = await client.put(
            f"/api/projects/{project_id}/entries/{notes}", json={"name": "nb"}, headers=ALICE
        )
        assert response.status_code == 200, response.text

    # After both runners resolved their paths through "notes".
    after_runner(monkeypatch, rename, at=2)
    step(
        fake_openai,
        call("write_file", {"path": "notes/new/a.md", "content": "a\n"}),
        call("write_file", {"path": "notes/new/b.md", "content": "b\n"}, index=1),
    )
    answer(fake_openai)
    response = await send(client, conversation_id)
    assert response.status_code == 201
    a, b = tool_rows(await rows(app, conversation_id))
    assert a["content"] == (
        "Created nb/new/a.md (version 1, 1 line, 2 B). Created the folder nb/new/."
    )
    assert b["content"] == "Created nb/new/b.md (version 1, 1 line, 2 B)."
    folders = await query(app, "SELECT COUNT(*) FROM project_entries WHERE name = 'new'")
    assert folders == [(1,)]
    assert (await query(app, "SELECT COUNT(*) FROM project_entries WHERE name = 'notes'")) == [
        (0,)
    ]


async def test_quota_version_caps_and_the_disk_floor_become_results(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, conversation_id = await project_chat(
        app, client, files={"big.bin.txt": b"x" * 1_000_000, "a.md": b"a\n"}
    )
    await execute(
        app,
        "INSERT INTO app_settings (key, value, updated_at) VALUES ('project_quota_mb', '1', 'now')",
    )
    monkeypatch.setattr(filestore, "VERSIONS_PER_FILE_MAX", 1)
    step(
        fake_openai,
        call("write_file", {"path": "c.md", "content": "c" * 60_000}),
        call("append_file", {"path": "a.md", "text": "more\n"}, index=1),
    )
    answer(fake_openai, "tried")
    assert (await send(client, conversation_id)).status_code == 201
    quota, capped = tool_rows(await rows(app, conversation_id))
    assert quota["tool_status"] == "error"
    assert quota["content"] == (
        "Error: Not written: the project owner's storage is full (976.6 KB of 1 MB used). Tell"
        " the user; deleting files or old versions frees space."
    )
    assert capped["content"] == (
        "Error: Not written: a.md has 1 versions, the most one file may keep. Tell the user;"
        " deleting old versions in its History makes room."
    )
    assert (await query(app, "SELECT COUNT(*) FROM project_entries WHERE name = 'c.md'")) == [
        (0,)
    ]
    monkeypatch.setattr(filestore, "disk_ok", lambda *args, **kwargs: False)
    step(fake_openai, call("write_file", {"path": "d.md", "content": "d"}))
    answer(fake_openai)
    assert (await send(client, conversation_id, "again")).status_code == 201
    low = tool_rows(await rows(app, conversation_id))[-1]
    assert low["content"].startswith("Error: Not written: the server is low on disk space")
    assert blobs_on_disk(app) == await blob_rows(app)
    assert project_id


# --- the change budget ---------------------------------------------------------------


async def test_the_change_budget_answers_later_writes_without_running_them(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, spy_calls: list[str]
) -> None:
    _, conversation_id = await project_chat(app, client)
    response = await client.put(
        "/api/admin/settings", json={"max_file_changes": 2}, headers=as_admin()
    )
    assert response.status_code == 200, response.text
    step(
        fake_openai,
        call("write_file", {"path": "a.md", "content": "a"}, index=0),
        call("write_file", {"path": "b.md", "content": "b"}, index=1),
        call("write_file", {"path": "c.md", "content": "c"}, index=2),
    )
    # A step without a write goes on as ever once the changes are used up.
    step(fake_openai, call("read_file", {"path": "a.md"}))
    step(fake_openai, call("write_file", {"path": "d.md", "content": "d"}))
    assert (await send(client, conversation_id)).status_code == 201
    results = tool_rows(await rows(app, conversation_id))
    assert [row["tool_status"] for row in results] == ["ok", "ok", "error", "ok", "error"]
    # The third is short of the changes its step's other calls take; once
    # they are stored, the fifth finds them used up.
    assert results[1]["content"].endswith("\n" + tools.last_change_note(2))
    assert results[2]["content"].startswith("Not written: the calls before this one in this step")
    assert results[4]["content"] == tools.changes_text(2)
    assert "has made 2 file changes" in results[4]["content"]
    # The third was refused inside its runner, the fifth never ran.
    assert spy_calls == ["write_file"] * 3 + ["read_file"]
    names = {row[0] for row in await query(app, "SELECT name FROM project_entries")}
    assert {"a.md", "b.md"} <= names and not {"c.md", "d.md"} & names


async def test_writes_refused_at_the_commit_leave_the_budget_unspent(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, conversation_id = await project_chat(app, client)
    await client.put("/api/admin/settings", json={"max_file_changes": 1}, headers=as_admin())
    seen = watch_steps(monkeypatch)

    async def yours_first() -> None:
        await replace(app, client, project_id, b"mine\n", "a.md")

    after_runner(monkeypatch, yours_first, at=1)
    step(
        fake_openai,
        call("write_file", {"path": "a.md", "content": "a"}, index=0),
        call("write_file", {"path": "b.md", "content": "b"}, index=1),
    )
    # a would have taken the last change; refused at the commit, it took
    # none, so c takes it and says so, and d ends the reply kept.
    step(fake_openai, call("write_file", {"path": "c.md", "content": "c"}, call_id="c1"))
    step(fake_openai, call("write_file", {"path": "d.md", "content": "d"}, call_id="d1"))
    response = await send(client, conversation_id, "files")
    assert response.status_code == 201, response.text
    assert response.json()["notices"][0]["code"] == "changes_limit"
    results = tool_rows(await rows(app, conversation_id))
    assert [row["tool_status"] for row in results] == ["error", "error", "ok", "error"]
    assert "named a.md appeared there while this call ran" in results[0]["content"]
    assert "Not written: the calls before" in results[1]["content"]
    assert not [row for row in results[:2] if "[This reply has now made" in row["content"]]
    assert [(s["exhausted"], s["told"]) for s in seen] == [
        (False, False),
        (True, True),
        (True, True),
    ]
    assert results[2]["content"] == "Created c.md (version 1, 1 line, 1 B).\n" + (
        tools.last_change_note(1)
    )
    assert results[3]["content"].startswith(tools.changes_text(1))
    assert await content(app, await file_of(app, "c.md")) == b"c"
    assert await content(app, await file_of(app, "a.md")) == b"mine\n"
    assert len(bodies(fake_openai)) == 3


async def test_the_note_goes_by_what_the_commit_stored_not_the_count_as_it_ran(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, conversation_id = await project_chat(app, client)
    await client.put("/api/admin/settings", json={"max_file_changes": 2}, headers=as_admin())
    seen = watch_steps(monkeypatch)

    async def yours_first() -> None:
        await replace(app, client, project_id, b"mine\n", "a.md")

    after_runner(monkeypatch, yours_first, at=1)
    # b ran as the last change; a refused at the commit, b took only one.
    step(
        fake_openai,
        call("write_file", {"path": "a.md", "content": "a"}, index=0),
        call("write_file", {"path": "b.md", "content": "b"}, index=1),
    )
    step(fake_openai, call("write_file", {"path": "c.md", "content": "c"}, call_id="c1"))
    answer(fake_openai, "made b and c")
    response = await send(client, conversation_id, "files")
    assert response.status_code == 201, response.text
    assert response.json()["assistant_message"]["content"] == "made b and c"
    results = tool_rows(await rows(app, conversation_id))
    assert [row["tool_status"] for row in results] == ["error", "ok", "ok"]
    assert results[1]["content"] == "Created b.md (version 1, 1 line, 1 B)."
    assert results[2]["content"] == "Created c.md (version 1, 1 line, 1 B).\n" + (
        tools.last_change_note(2)
    )
    assert [(s["exhausted"], s["told"]) for s in seen] == [(False, False), (True, True)]


async def test_a_last_change_renamed_longer_meanwhile_keeps_its_note(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, conversation_id = await project_chat(app, client)
    await client.put("/api/admin/settings", json={"max_file_changes": 2}, headers=as_admin())
    notes = (await query(app, "SELECT id FROM project_entries WHERE name = 'notes'"))[0][0]

    async def rename() -> None:
        response = await client.put(
            f"/api/projects/{project_id}/entries/{notes}", json={"name": "n" * 120}, headers=ALICE
        )
        assert response.status_code == 200, response.text

    after_runner(monkeypatch, rename, at=1)
    # The file and its new folder take both changes; the path as it is now
    # outruns the draft, so the result names it as the call read it.
    step(fake_openai, call("write_file", {"path": "notes/new/a.md", "content": "a\n"}))
    step(fake_openai, call("write_file", {"path": "b.md", "content": "b"}))
    response = await send(client, conversation_id, "files")
    assert response.status_code == 201, response.text
    assert response.json()["notices"][0]["code"] == "changes_limit"
    assert len(bodies(fake_openai)) == 2
    first, _ = tool_rows(await rows(app, conversation_id))
    assert first["content"] == (
        "Created notes/new/a.md (version 1, 1 line, 2 B). Created the folder notes/new/.\n"
        + tools.last_change_note(2)
    )


# --- the change limit keeps what the reply made ----------------------------------------

KEPT = {
    "code": "changes_limit",
    "detail": (
        "This reply stopped at its limit of 3 file changes. The files it changed are kept; ask"
        " for the rest in your next message."
    ),
}


def six_then_three_again(fake: FakeOpenAI) -> None:
    """What four of five models did at a limit of 3: six files in one step,
    then the three refused ones again."""
    step(
        fake,
        *(
            call("write_file", {"path": f"a{n}.md", "content": f"{n}\n"}, index=n - 1)
            for n in range(1, 7)
        ),
    )
    step(
        fake,
        *(
            call("write_file", {"path": f"a{n}.md", "content": f"{n}\n"}, index=n - 4)
            for n in range(4, 7)
        ),
    )


async def turn_ends(app: FastAPI, conversation_id: str) -> list[tuple[str, str | None]]:
    return [
        (row[0], row[1])
        for row in await query(
            app,
            "SELECT role, turn_end FROM messages WHERE conversation_id = ?"
            " ORDER BY created_at, rowid",
            conversation_id,
        )
    ]


async def kept_three(app: FastAPI, conversation_id: str, turn_id: str) -> None:
    """The measured case's turn as stored: kept whole, a1–a3 with their
    versions, the note on a3, nothing of a4–a6, no answer row, the last row
    marked."""
    stored = await rows(app, conversation_id)
    assert [row["role"] for row in stored] == ["user", "assistant"] + ["tool"] * 6 + [
        "assistant"
    ] + ["tool"] * 3
    results = tool_rows(stored)
    assert [row["tool_status"] for row in results] == ["ok"] * 3 + ["error"] * 6
    assert [row["content"] for row in results[:3]] == [
        "Created a1.md (version 1, 1 line, 2 B).",
        "Created a2.md (version 1, 1 line, 2 B).",
        "Created a3.md (version 1, 1 line, 2 B).\n" + tools.last_change_note(3),
    ]
    assert "has now made 3 file changes, the most one reply may." in results[2]["content"]
    # Past it in its step: the used-up answer, as before the note.
    assert all(
        row["content"].startswith("Not written: the calls before this one in this step take the"
        " last of the 3 file changes")
        for row in results[3:6]
    )
    assert all(row["content"].startswith(tools.changes_text(3)) for row in results[6:])
    ends = await turn_ends(app, conversation_id)
    assert ends[-1] == ("tool", "changes_limit")
    assert all(end is None for _, end in ends[:-1])
    for n in range(1, 4):
        (version,) = await versions(app, await file_of(app, f"a{n}.md"))
        assert (version["action"], version["turn_id"], version["undone_at"]) == (
            "created",
            turn_id,
            None,
        )
        assert await content(app, await file_of(app, f"a{n}.md")) == f"{n}\n".encode()
    names = {row[0] for row in await query(app, "SELECT name FROM project_entries")}
    assert not {"a4.md", "a5.md", "a6.md"} & names
    assert await draft_of(app, conversation_id) is None


async def test_writes_after_the_limit_end_the_reply_and_keep_what_it_made(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    spy_calls: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, conversation_id = await project_chat(app, client)
    await client.put("/api/admin/settings", json={"max_file_changes": 3}, headers=as_admin())
    caplog.set_level(logging.INFO, logger="bungalow")
    six_then_three_again(fake_openai)
    events = sse(await send(client, conversation_id, "create six files", stream=True))
    end = events[-1]
    assert [event["type"] for event in events].count("done") == 1
    assert not [event for event in events if event["type"] == "error"]
    turn_id = end["turn_id"]
    assert end == {
        "type": "done",
        "content": "",
        "reasoning": None,
        "finish_reason": "tool_calls",
        "prompt_tokens": end["prompt_tokens"],
        "turn_id": turn_id,
        "steps": 2,
        "notices": [KEPT],
    }
    # No request after the step that wrote past the limit; its writes never ran.
    assert len(bodies(fake_openai)) == 2
    assert spy_calls == ["write_file"] * 6
    await kept_three(app, conversation_id, turn_id)
    ends = [r.getMessage() for r in caplog.records if r.getMessage().startswith("tool turn ")]
    assert [line.split(" end=")[1].split()[0] for line in ends] == ["changes_limit"]
    assert "changes=3" in ends[0]
    # No sweep takes it for a turn left unfinished: not the startup one either.
    data_dir = app.state.settings.data_dir
    conn = await connect(db_path(data_dir))
    try:
        assert await turns.unfinished_turns(conn) == []
        assert (await turns.sweep_unfinished(conn, data_dir)).count == 0
    finally:
        await conn.close()
    await kept_three(app, conversation_id, turn_id)
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    assert len(detail["messages"]) == 12 and detail["draft"] is None


async def test_the_buffered_kept_end_is_a_201_with_the_notice(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    await client.put("/api/admin/settings", json={"max_file_changes": 3}, headers=as_admin())
    six_then_three_again(fake_openai)
    response = await send(client, conversation_id, "create six files")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["assistant_message"] is None
    assert body["notices"] == [KEPT]
    assert body["user_message"]["content"] == "create six files"
    assert body["turn_id"] == body["user_message"]["id"]
    assert [row["role"] for row in body["step_messages"]] == ["assistant"] + ["tool"] * 6 + [
        "assistant"
    ] + ["tool"] * 3
    assert len(bodies(fake_openai)) == 2
    await kept_three(app, conversation_id, body["turn_id"])


async def test_a_model_that_answers_after_the_limit_gets_an_ordinary_done(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    await client.put("/api/admin/settings", json={"max_file_changes": 3}, headers=as_admin())
    step(
        fake_openai,
        *(
            call("write_file", {"path": f"a{n}.md", "content": f"{n}\n"}, index=n - 1)
            for n in range(1, 7)
        ),
    )
    answer(fake_openai, "I made a1 to a3; ask me for the other three.")
    events = sse(await send(client, conversation_id, "create six files", stream=True))
    end = events[-1]
    assert (end["type"], end["content"]) == ("done", "I made a1 to a3; ask me for the other three.")
    assert "notices" not in end
    assert not [event for event in events if event.get("code") == "changes_limit"]
    stored = await rows(app, conversation_id)
    assert stored[-1]["role"] == "assistant" and stored[-1]["tool_calls"] is None
    assert all(turn_end is None for _, turn_end in await turn_ends(app, conversation_id))
    # A later step without a write, then the answer: ordinary too, buffered.
    await client.put("/api/admin/settings", json={"max_file_changes": 1}, headers=as_admin())
    step(fake_openai, call("write_file", {"path": "b.md", "content": "b"}))
    step(fake_openai, call("read_file", {"path": "b.md"}))
    answer(fake_openai, "made b")
    response = await send(client, conversation_id, "one more")
    assert response.status_code == 201, response.text
    assert response.json()["assistant_message"]["content"] == "made b"
    assert not [n for n in response.json()["notices"] if n["code"] == "changes_limit"]


async def test_the_write_that_takes_the_last_change_says_so_and_the_next_ends_kept(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    spy_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await project_chat(app, client)
    await client.put("/api/admin/settings", json={"max_file_changes": 1}, headers=as_admin())
    seen = watch_steps(monkeypatch)
    # The first write takes the last change and is told so: the second
    # ends the reply at once, with no refusal step before it.
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a"}))
    step(fake_openai, call("write_file", {"path": "b.md", "content": "b"}))
    events = sse(await send(client, conversation_id, "make two", stream=True))
    end = events[-1]
    assert (end["type"], end["content"], end["steps"]) == ("done", "", 2)
    assert end["notices"][0]["code"] == "changes_limit"
    assert len(bodies(fake_openai)) == 2 and spy_calls == ["write_file"]
    assert [(s["exhausted"], s["told"], s["kept"]) for s in seen] == [
        (True, True, False),
        (True, True, True),
    ]
    assert tools.last_change_note(1) == (
        "[This reply has now made 1 file change, the most one reply may. Don't call write_file,"
        " edit_file or append_file again in this reply: answer now, saying what you changed and"
        " what is left; the user can ask for the rest in their next message.]"
    )
    first, second = tool_rows(await rows(app, conversation_id))
    assert first["content"] == "Created a.md (version 1, 1 line, 1 B).\n" + (
        tools.last_change_note(1)
    )
    # The chip's line and the event are those of any stored write.
    assert (first["tool_status"], first["tool_summary"]) == ("ok", "Created a.md")
    results = [event for event in events if event["type"] == "tool_result"]
    assert [(event["ok"], event["summary"]) for event in results] == [
        (True, "Created a.md"),
        (False, "Not written: this reply's file changes are used up"),
    ]
    assert second["content"].startswith(tools.changes_text(1))
    assert await turn_ends(app, conversation_id) == [
        ("user", None),
        ("assistant", None),
        ("tool", None),
        ("assistant", None),
        ("tool", "changes_limit"),
    ]
    names = {row[0] for row in await query(app, "SELECT name FROM project_entries")}
    assert "a.md" in names and "b.md" not in names


async def test_a_model_that_heeds_the_note_answers_with_no_failed_chips(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    await client.put("/api/admin/settings", json={"max_file_changes": 1}, headers=as_admin())
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a"}))
    answer(fake_openai, "made a.md; ask me for the rest")
    events = sse(await send(client, conversation_id, "make two", stream=True))
    end = events[-1]
    assert (end["type"], end["content"]) == ("done", "made a.md; ask me for the rest")
    assert "notices" not in end
    assert [event["ok"] for event in events if event["type"] == "tool_result"] == [True]
    (result,) = tool_rows(await rows(app, conversation_id))
    assert result["tool_status"] == "ok"
    assert result["content"].endswith(".\n" + tools.last_change_note(1))
    assert all(turn_end is None for _, turn_end in await turn_ends(app, conversation_id))


async def test_the_kept_end_is_marked_in_its_steps_own_commit(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await project_chat(app, client)
    await client.put("/api/admin/settings", json={"max_file_changes": 1}, headers=as_admin())
    seen = watch_commits(monkeypatch, app, conversation_id)
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a"}))
    step(fake_openai, call("write_file", {"path": "b.md", "content": "b"}))
    response = await send(client, conversation_id, "make two")
    assert response.status_code == 201, response.text
    assert response.json()["notices"][0]["code"] == "changes_limit"
    # Every committed state: a sweep would take the turn back after the
    # first step, but never once the kept step's two rows are there.
    assert (1, True) in seen
    assert [unfinished for count, unfinished in seen if count == 2] == [False, False]
    assert (await turn_ends(app, conversation_id))[-1] == ("tool", "changes_limit")


@pytest.mark.parametrize("before", [True, False], ids=["before_its_commit", "after_it"])
async def test_a_stop_at_the_kept_step_takes_it_back_unmarked_or_is_refused(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    before: bool,
) -> None:
    _, conversation_id = await project_chat(app, client)
    await client.put("/api/admin/settings", json={"max_file_changes": 1}, headers=as_admin())
    stops: list[bool] = []
    insert, release = turnrun._insert_message, turnrun._release_placed
    released = [0]

    async def inserting(conn: Any, chat: str, message: dict[str, Any]) -> None:
        if before and (message.get("content") or "").startswith(tools.changes_text(1)):
            stops.append(hub.cancel(conversation_id))
        await insert(conn, chat, message)

    async def releasing(*args: Any) -> None:
        released[0] += 1
        if not before and released[0] == 2:
            stops.append(hub.cancel(conversation_id))
        await release(*args)

    async def fails(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("revert failed")

    monkeypatch.setattr(turnrun, "_insert_message", inserting)
    monkeypatch.setattr(turnrun, "_release_placed", releasing)
    # The revert failing too: what is left must be a turn the sweeps take back.
    monkeypatch.setattr(filestore, "revert_turn", fails)
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a"}))
    step(fake_openai, call("write_file", {"path": "b.md", "content": "b"}))
    end = sse(await send(client, conversation_id, "make two", stream=True))[-1]
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        unfinished = await turns.unfinished_turns(conn, [conversation_id])
    finally:
        await conn.close()
    ends = await turn_ends(app, conversation_id)
    if before:
        # Stopped inside the step's transaction: nothing of it stored.
        assert stops == [True]
        assert (end["type"], end["files_pending"]) == ("cancelled", True)
        assert ends[-1] == ("tool", None) and len(ends) == 3
        assert unfinished == [(conversation_id, (await rows(app, conversation_id))[0]["id"])]
    else:
        # Past the commit that marks it, the turn is settled: kept.
        assert stops == [False]
        assert end["type"] == "done" and end["notices"][0]["code"] == "changes_limit"
        assert ends[-1] == ("tool", "changes_limit")
        assert unfinished == []


async def test_the_loop_guard_on_a_write_past_the_limit_keeps_the_reply(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, spy_calls: list[str]
) -> None:
    _, conversation_id = await project_chat(app, client)
    await client.put("/api/admin/settings", json={"max_file_changes": 1}, headers=as_admin())
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a"}))
    # The same write three times in one step trips the guard before it runs.
    step(
        fake_openai,
        *(
            call("write_file", {"path": "b.md", "content": "b"}, index=n, call_id=f"b{n}")
            for n in range(3)
        ),
    )
    end = sse(await send(client, conversation_id, "make files", stream=True))[-1]
    assert end["type"] == "done" and end["steps"] == 1
    assert end["notices"][0]["code"] == "changes_limit"
    assert "limit of 1 file change." in end["notices"][0]["detail"]
    assert len(bodies(fake_openai)) == 2 and spy_calls == ["write_file"]
    # The turn ends on the step before: the tripping one isn't stored.
    assert await turn_ends(app, conversation_id) == [
        ("user", None),
        ("assistant", None),
        ("tool", "changes_limit"),
    ]
    assert await content(app, await file_of(app, "a.md")) == b"a"


async def test_the_step_limit_on_a_write_past_the_limit_keeps_the_reply(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    await client.put(
        "/api/admin/settings", json={"max_file_changes": 1, "max_tool_steps": 1}, headers=as_admin()
    )
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a"}))
    step(fake_openai, call("write_file", {"path": "b.md", "content": "b"}))
    response = await send(client, conversation_id, "files")
    assert response.status_code == 201, response.text
    assert response.json()["notices"][0]["code"] == "changes_limit"
    assert len(bodies(fake_openai)) == 2
    assert await turn_ends(app, conversation_id) == [
        ("user", None),
        ("assistant", None),
        ("tool", "changes_limit"),
    ]
    assert await content(app, await file_of(app, "a.md")) == b"a"


async def test_other_ends_past_the_limit_still_take_the_reply_back(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    await client.put(
        "/api/admin/settings", json={"max_file_changes": 1, "max_tool_steps": 2}, headers=as_admin()
    )
    # The guard tripping on a read, a write beside it: removed, as ever.
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a"}))
    step(
        fake_openai,
        *(call("read_file", {"path": "a.md"}, index=n, call_id=f"r{n}") for n in range(3)),
        call("write_file", {"path": "b.md", "content": "b"}, index=3),
    )
    end = sse(await send(client, conversation_id, "make files", stream=True))[-1]
    assert (end["type"], end["error"]) == ("error", "loop_guard")
    assert "changes_exhausted" not in end
    assert end["detail"].startswith("Stopped: the model repeated the same file call 3 times.")
    assert end["files"]["removed"][0]["path"] == "a.md"
    assert await rows(app, conversation_id) == []
    assert await draft_of(app, conversation_id) == "make files"
    # The step limit on a read past the limit: removed too.
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a"}))
    step(fake_openai, call("list_files", {}))
    step(fake_openai, call("read_file", {"path": "a.md"}))
    buffered = await send(client, conversation_id, "again")
    assert buffered.status_code == 422
    assert buffered.json()["error"] == "step_limit" and "changes_exhausted" not in buffered.json()
    assert buffered.json()["files"]["removed"][0]["path"] == "a.md"
    assert await rows(app, conversation_id) == []


async def test_the_next_send_replays_a_kept_turn_as_stored(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    await client.put("/api/admin/settings", json={"max_file_changes": 1}, headers=as_admin())
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a"}, call_id="w1"))
    step(fake_openai, call("write_file", {"path": "b.md", "content": "b"}, call_id="w2"))
    response = await send(client, conversation_id, "make two")
    assert response.status_code == 201, response.text
    assert response.json()["notices"][0]["code"] == "changes_limit"
    kept = await rows(app, conversation_id)
    answer(fake_openai, "b is next")
    response = await send(client, conversation_id, "what is left?")
    assert response.status_code == 201, response.text
    # The pre-flight sweep left it alone: no earlier reply taken back.
    assert response.json()["notices"] == []
    assert (await rows(app, conversation_id))[: len(kept)] == kept
    sent = bodies(fake_openai)[-1]["messages"]
    turn = [m for m in sent if m["role"] != "system"]
    assert [m["role"] for m in turn] == ["user"] + ["assistant", "tool"] * 2 + ["user"]
    assert [[call_["id"] for call_ in m["tool_calls"]] for m in turn[1:5:2]] == [["w1"], ["w2"]]
    assert [m["tool_call_id"] for m in turn[2:5:2]] == ["w1", "w2"]
    # Each result as stored, byte for byte: the note on the first included.
    stored = [row["content"] for row in tool_rows(kept)]
    assert [m["content"] for m in turn[2:5:2]] == stored
    assert stored[0].endswith(".\n" + tools.last_change_note(1))
    assert stored[1].startswith(tools.changes_text(1))
    assert turn[5] == {"role": "user", "content": "what is left?"}
    assert await content(app, await file_of(app, "a.md")) == b"a"


async def test_the_meter_and_compaction_take_a_kept_turn_as_finished(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    await client.put("/api/admin/settings", json={"max_file_changes": 1}, headers=as_admin())
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a"}))
    step(fake_openai, call("write_file", {"path": "b.md", "content": "b"}))
    response = await send(client, conversation_id, "make two")
    assert response.json()["notices"][0]["code"] == "changes_limit"
    first, second = [row["id"] for row in await rows(app, conversation_id) if row["tool_calls"]]
    last = (await rows(app, conversation_id))[-1]["id"]
    # Its latest reply is its last step: that step's own trace is not in its count.
    await execute(app, "UPDATE messages SET reasoning = ? WHERE id = ?", "r" * 4000, first)
    await execute(
        app,
        "UPDATE messages SET reasoning = ?, prompt_tokens = 50000 WHERE id = ?",
        "r" * 8000,
        second,
    )

    async def context() -> dict[str, Any]:
        detail = await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)
        return detail.json()["context"]

    assert (await context())["measured"] == 50000 - 1000
    # Flattened (the model lost its tools): the last step's call and result
    # came after its count, so they are in what comes on top.
    await execute(app, "UPDATE model_settings SET tools = 0")
    assert (await context())["added_estimate"] >= len(tools.changes_text(1)) // 4
    await execute(app, "UPDATE model_settings SET tools = 1")
    for n in range(2):
        answer(fake_openai, f"answer {n}")
        assert (await send(client, conversation_id, f"question {n}")).status_code == 201
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    assert detail["compact"] == {"kept_exchanges": 2, "cutoff_id": last, "blocked": None}
    fake_openai.script("the summary")
    response = await client.post(f"/api/conversations/{conversation_id}/compact", headers=ALICE)
    assert response.status_code == 202, response.text
    await wait_until(lambda: hub.get(conversation_id) is None)
    summary = await query(app, "SELECT summary, summary_upto_message_id FROM conversations")
    assert summary == [("the summary", last)]


async def test_undo_takes_a_kept_turn_back_like_any_other(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    project_id, conversation_id = await project_chat(app, client)
    assert (await put_file(client, project_id, b"one\n", "old.md")).status_code in (200, 201)
    upload_id = await file_of(app, "old.md")
    await client.put("/api/admin/settings", json={"max_file_changes": 2}, headers=as_admin())
    step(
        fake_openai,
        call("write_file", {"path": "new.md", "content": "new"}, index=0),
        call("write_file", {"path": "old.md", "content": "two\n"}, index=1),
    )
    step(fake_openai, call("write_file", {"path": "more.md", "content": "more"}))
    response = await send(client, conversation_id, "change them")
    assert response.json()["notices"][0]["code"] == "changes_limit"
    assert len(bodies(fake_openai)) == 2
    assert await content(app, upload_id) == b"two\n"
    last = (await rows(app, conversation_id))[-1]
    first = (await rows(app, conversation_id))[0]
    response = await client.post(
        f"/api/conversations/{conversation_id}/undo",
        json={"user_id": first["id"], "reply_id": last["id"]},
        headers=ALICE,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["draft"] == "change them"
    assert [item["path"] for item in body["files"]["undone"]] == ["old.md"]
    assert [item["path"] for item in body["files"]["removed"]] == ["new.md"]
    assert await rows(app, conversation_id) == []
    assert await content(app, upload_id) == b"one\n"
    names = {row[0] for row in await query(app, "SELECT name FROM project_entries")}
    assert "new.md" not in names and "old.md" in names


# --- usage, a cancel, the blobs a step placed -----------------------------------------------


async def test_a_reply_without_usage_writes_nothing(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, spy_calls: list[str]
) -> None:
    _, conversation_id = await project_chat(app, client)
    fake_openai.stream_usage = False
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a"}))
    answer(fake_openai)
    assert (await send(client, conversation_id)).status_code == 201
    (row,) = tool_rows(await rows(app, conversation_id))
    assert (row["tool_status"], row["content"]) == ("error", tools.NO_USAGE_TEXT)
    assert spy_calls == []


async def test_a_cancel_between_the_blob_and_the_commit_leaves_nothing(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await project_chat(app, client)
    before = blobs_on_disk(app)
    placed: list[str] = []
    real = tools.run_call

    async def cancelled(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        result = await real(ctx, step_call, **kwargs)
        placed.extend(kwargs["writes"].placed)
        assert ctx.live == set(placed)
        hub.cancel(conversation_id)
        await asyncio.sleep(0)
        return result

    monkeypatch.setattr(tools, "run_call", cancelled)
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a" * 100}))
    events = sse(await send(client, conversation_id, "write", stream=True))
    assert events[-1]["type"] == "cancelled" and "files" not in events[-1]
    assert await rows(app, conversation_id) == []
    assert await draft_of(app, conversation_id) == "write"
    assert len(placed) == 1 and blobs_on_disk(app) == before
    assert app.state.store_live == set()


async def test_placed_blobs_are_released_when_run_call_replaced_the_result(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await project_chat(app, client)
    before = blobs_on_disk(app)
    real = filestore.write_text_blob

    def placed_then_failed(*args: Any, **kwargs: Any) -> bool:
        real(*args, **kwargs)
        raise RuntimeError("after placing")

    monkeypatch.setattr(filestore, "write_text_blob", placed_then_failed)
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a"}))
    answer(fake_openai)
    assert (await send(client, conversation_id)).status_code == 201
    (row,) = tool_rows(await rows(app, conversation_id))
    assert row["content"] == tools.INTERNAL_TEXT
    assert blobs_on_disk(app) == before and app.state.store_live == set()


async def test_the_events_carry_the_file_and_the_kind_of_version_only(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    secret = "SECRET-CONTENT-" * 20
    step(
        fake_openai,
        call("write_file", {"path": "a.md", "content": secret}, call_id="w1"),
        call("append_file", {"path": "notes/plan.md", "text": secret}, index=1, call_id="w2"),
    )
    answer(fake_openai)
    events = sse(await send(client, conversation_id, stream=True))
    results = [e for e in events if e["type"] == "tool_result"]
    a = await file_of(app, "a.md")
    plan = await file_of(app, "plan.md")
    assert [e["change"] for e in results] == [
        {"file_id": a, "action": "created"},
        {"file_id": plan, "action": "appended"},
    ]
    for event in events:
        assert "SECRET" not in json.dumps(event)


async def test_a_write_with_no_room_gets_the_write_no_room_text(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, spy_calls: list[str]
) -> None:
    _, conversation_id = await project_chat(app, client, context_length=8192)
    step(
        fake_openai,
        call("write_file", {"path": "a.md", "content": "a"}, index=0),
        call("read_file", {"path": "notes/plan.md"}, index=1),
    )
    answer(fake_openai, "with what I have")
    response = await send(client, conversation_id, "y" * 6400)
    assert response.status_code == 201, response.text
    write, read = tool_rows(await rows(app, conversation_id))
    assert write["content"] == tools.NO_ROOM_WRITE_TEXT
    assert read["content"] == tools.NO_ROOM_TEXT
    assert spy_calls == []


# --- the commit's edges ----------------------------------------------------------------


async def test_a_step_whose_rows_fail_after_the_belt_leaves_no_version(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await project_chat(app, client)
    real = turnrun._insert_message

    async def failing(conn: Any, chat_id: str, message: dict[str, Any]) -> None:
        if message["role"] == "tool":
            raise RuntimeError("the row couldn't be stored")
        await real(conn, chat_id, message)

    monkeypatch.setattr(turnrun, "_insert_message", failing)
    every = {"path": "notes/plan.md", "old_text": "plan", "new_text": "p", "replace_all": True}
    step(fake_openai, call("edit_file", every))
    events = sse(await send(client, conversation_id, "edit", stream=True))
    assert events[-1]["type"] == "error" and events[-1]["error"] == "internal"
    assert "files" not in events[-1]
    # The versions went with the step's rollback: nothing to take back.
    assert [v["action"] for v in await versions(app, await file_of(app, "plan.md"))] == [
        "uploaded"
    ]
    assert blobs_on_disk(app) == await blob_rows(app)


async def test_the_blob_is_written_even_when_the_person_has_those_bytes(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, conversation_id = await project_chat(
        app, client, files={"a.md": b"the same bytes\n"}
    )
    holder = await file_of(app, "a.md")

    async def delete_the_only_holder() -> None:
        response = await client.delete(
            f"/api/projects/{project_id}/entries/{holder}", headers=ALICE
        )
        assert response.status_code in (200, 204), response.text

    after_runner(monkeypatch, delete_the_only_holder, calls=("write_file",))
    step(fake_openai, call("write_file", {"path": "b.md", "content": "the same bytes\n"}))
    answer(fake_openai)
    assert (await send(client, conversation_id)).status_code == 201
    copy = await file_of(app, "b.md")
    assert await content(app, copy) == b"the same bytes\n"


async def test_a_deleted_files_change_says_so_while_a_sent_copy_keeps_its_version(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    from test_project_attach import attach, chat

    project_id, conversation_id = await project_chat(app, client)
    step(fake_openai, call("write_file", {"path": "drafts/a.md", "content": "kept\n"}))
    answer(fake_openai)
    assert (await send(client, conversation_id, "write")).status_code == 201
    entry_id = await file_of(app, "a.md")
    (version,) = await versions(app, entry_id)
    entry = {"id": entry_id, "latest": {"id": version["id"]}}
    attached = await attach(client, project_id, entry)
    assert attached.status_code in (200, 201), attached.text
    other = await chat(client, project_id)
    answer(fake_openai, "seen")
    sent = await send(client, other, "look", attachment_ids=[attached.json()["id"]])
    assert sent.status_code == 201, sent.text
    response = await client.delete(f"/api/projects/{project_id}/entries/{entry_id}", headers=ALICE)
    assert response.status_code in (200, 204)
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    change = next(m for m in detail["messages"] if m["role"] == "tool")["change"]
    assert change == {
        "file_id": None,
        "path": "drafts/a.md",
        "version_id": version["id"],
        "number": 1,
        "parent_version_id": None,
        "turn_base_version_id": None,
        "action": "created",
        "latest_number": None,
        "gone": True,
        "version_gone": True,
        "undone": False,
    }


async def test_another_chats_write_mid_step_changes_an_edit_and_stacks_under_a_rewrite(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_project_attach import chat
    from test_revert import tool_write

    project_id, conversation_id = await project_chat(
        app, client, files={"a.md": b"alpha\n", "b.md": b"beta\n"}
    )
    other = await chat(client, project_id)
    a, b = await file_of(app, "a.md"), await file_of(app, "b.md")

    async def the_other_chat_writes() -> None:
        await tool_write(app, project_id, other, "their-turn", "theirs a\n", entry_id=a)
        await tool_write(app, project_id, other, "their-turn", "theirs b\n", entry_id=b)

    after_runner(monkeypatch, the_other_chat_writes, at=2)
    step(
        fake_openai,
        call("edit_file", {"path": "a.md", "old_text": "alpha", "new_text": "ALPHA"}),
        call("write_file", {"path": "b.md", "content": "mine\n"}, index=1),
    )
    answer(fake_openai)
    assert (await send(client, conversation_id)).status_code == 201
    edited, rewritten = tool_rows(await rows(app, conversation_id))
    assert edited["content"] == (
        "Error: a.md changed while this call ran (it is now version 2). Read it again, then call"
        " edit_file with old_text copied from the file as it is now."
    )
    assert rewritten["content"].startswith("Wrote b.md (version 3,")
    assert await content(app, a) == b"theirs a\n"
    assert await content(app, b) == b"mine\n"
    their, mine = (await versions(app, b))[1:]
    assert their["conversation_id"] == other and mine["parent_version_id"] == their["id"]
