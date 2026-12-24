"""Taking back a reply that changed files, through the routes: Undo with
its lock, its file digest and 409 ``files_changed``; ``GET …/file-changes``
for the running turn and the last; Stop and every early end reverting and
saying so (``files``); a revert that fails keeping the reply
(``files_pending``) for Undo or the next sweep; the pre-flight sweeps'
``busy`` and their notice; a chat's delete under its lock. Then what later
requests carry of a write (the stand-in, flattened calls), the detail's
clipped arguments, logs with no path or content, isolation, and the admin's
change limit."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import app_with, as_admin, as_user, set_project_mode
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_files_upload import execute, new_project, query
from test_project_attach import JSON, chat, upload
from test_revert import content, history
from test_tool_loop import (
    ALICE,
    PLAN,
    answer,
    bodies,
    call,
    compact,
    draft_of,
    project_chat,
    rows,
    send,
    sse,
    step,
    wait_until,
)
from test_write_loop import after_runner, file_of, replace, tool_rows

from bungalow import compaction, deletion, filestore, toolloop, tools, turnrun, turns, upstream
from bungalow.config import load_settings
from bungalow.db import connect, db_path, get_db
from bungalow.routes import conversations as routes
from bungalow.streamhub import hub

EDIT = {"path": "notes/plan.md", "old_text": "plan line 1\n", "new_text": "PLAN ONE\n"}
EDITED = PLAN.replace("plan line 1\n", "PLAN ONE\n").encode()


async def written_turn(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> tuple[str, str, dict[str, Any]]:
    """A project chat whose last turn edited notes/plan.md and created
    new.md: ``(project id, conversation id, the send's body)``."""
    project_id, conversation_id = await project_chat(app, client)
    step(
        fake_openai,
        call("edit_file", EDIT, call_id="e1"),
        call("write_file", {"path": "new.md", "content": "fresh\n"}, index=1, call_id="w1"),
    )
    answer(fake_openai, "done both")
    response = await send(client, conversation_id, "change things")
    assert response.status_code == 201, response.text
    return project_id, conversation_id, response.json()


async def file_changes(client: httpx.AsyncClient, conversation_id: str, uid: str = "alice") -> Any:
    return await client.get(
        f"/api/conversations/{conversation_id}/file-changes", headers=as_user(uid)
    )


async def undo(client: httpx.AsyncClient, conversation_id: str, **body: Any) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{conversation_id}/undo", json=body or None, headers=ALICE
    )


async def entry_exists(app: FastAPI, name: str) -> bool:
    return bool(await query(app, "SELECT 1 FROM project_entries WHERE name = ?", name))


def report(**lists: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    return {name: [] for name in filestore.REPORT_LISTS} | lists


# --- Undo ------------------------------------------------------------------------------


async def test_undo_takes_the_files_back_and_says_so(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id, body = await written_turn(app, client, fake_openai)
    plan, new = await file_of(app, "plan.md"), await file_of(app, "new.md")
    preview = (await file_changes(client, conversation_id)).json()
    assert preview == {
        "turn_id": body["turn_id"],
        "running": False,
        "files": [
            {"file_id": new, "path": "new.md", "created": True, "outcome": "remove"},
            {"file_id": plan, "path": "notes/plan.md", "created": False, "outcome": "undo"},
        ],
        "digest": preview["digest"],
        "mail": {"withdrawn": [], "kept": [], "returned": [], "answered": [], "replies": []},
        "mail_digest": preview["mail_digest"],
    }
    assert len(preview["digest"]) == 16
    response = await undo(
        client,
        conversation_id,
        user_id=body["turn_id"],
        reply_id=body["assistant_message"]["id"],
        files=preview["digest"],
    )
    assert response.status_code == 200, response.text
    out = response.json()
    assert out["draft"] == "change things"
    assert out["files"] == report(
        undone=[{"file_id": plan, "path": "notes/plan.md"}],
        removed=[{"file_id": new, "path": "new.md"}],
    )
    assert await content(app, plan) == PLAN.encode()
    assert not await entry_exists(app, "new.md")
    assert await history(app, plan) == [
        (1, "uploaded", 0, None),
        (2, "edited", 1, None),
        (3, "reverted", 0, 1),
    ]
    assert await rows(app, conversation_id) == []
    empty = (await file_changes(client, conversation_id)).json()
    assert (empty["turn_id"], empty["files"]) == (None, [])
    assert empty["digest"] == filestore.changes_digest([])


async def test_undo_refuses_a_file_digest_that_no_longer_holds(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    project_id, conversation_id, body = await written_turn(app, client, fake_openai)
    expected = {"user_id": body["turn_id"], "reply_id": body["assistant_message"]["id"]}
    first = (await file_changes(client, conversation_id)).json()["digest"]
    await replace(app, client, project_id, b"yours now\n", "notes/plan.md")
    refused = await undo(client, conversation_id, **expected, files=first)
    assert refused.status_code == 409
    assert refused.json() == {"detail": {"error": "files_changed"}}
    assert len(await rows(app, conversation_id)) == 5  # nothing undone
    # A moved conversation is still "stale", checked first.
    stale = await undo(client, conversation_id, user_id="nope", reply_id=None, files=first)
    assert stale.json() == {"detail": {"error": "stale"}}
    fresh = (await file_changes(client, conversation_id)).json()
    kept = next(item for item in fresh["files"] if item["path"] == "notes/plan.md")
    assert (kept["outcome"], kept["why"], kept["by"]) == ("keep", "changed", {"kind": "you"})
    done = await undo(client, conversation_id, **expected, files=fresh["digest"])
    assert done.status_code == 200, done.text
    plan = await file_of(app, "plan.md")
    assert done.json()["files"]["kept"] == [
        {"file_id": plan, "path": "notes/plan.md", "why": "changed", "by": {"kind": "you"}}
    ]
    assert await content(app, plan) == b"yours now\n"


async def test_undo_takes_the_write_lock_before_it_reads(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id, _ = await written_turn(app, client, fake_openai)
    seen: list[bool] = []
    real = routes._undo_rows

    async def watched(db: aiosqlite.Connection, *args: Any) -> Any:
        seen.append(db.in_transaction)
        return await real(db, *args)

    monkeypatch.setattr(routes, "_undo_rows", watched)
    assert (await undo(client, conversation_id)).status_code == 200
    assert seen == [True]


async def test_undo_answers_busy_when_the_lock_cant_be_had(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id, _ = await written_turn(app, client, fake_openai)

    class Locked:
        def __init__(self, db: aiosqlite.Connection) -> None:
            self.db = db

        def execute(self, sql: str, *args: Any) -> Any:
            if sql == "BEGIN IMMEDIATE":

                async def refuse() -> None:
                    raise aiosqlite.OperationalError("database is locked")

                return refuse()
            return self.db.execute(sql, *args)

        def __getattr__(self, name: str) -> Any:
            return getattr(self.db, name)

    async def locked_db() -> AsyncIterator[Any]:
        db = await connect(db_path(app.state.settings.data_dir))
        try:
            yield Locked(db)
        finally:
            await db.close()

    app.dependency_overrides[get_db] = locked_db
    try:
        response = await undo(client, conversation_id)
    finally:
        app.dependency_overrides.clear()
    assert (response.status_code, response.json()) == (503, {"detail": {"error": "busy"}})
    assert len(await rows(app, conversation_id)) == 5


async def test_file_changes_describes_the_running_turn_then_the_last(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    gate = asyncio.Event()
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a\n"}))
    fake_openai.script_stream(["half", gate, " the answer"])
    task = asyncio.create_task(send(client, conversation_id, "write", stream=True))
    await wait_until(lambda: hub.get(conversation_id) is not None)
    await wait_until(lambda: any(e["type"] == "step" for e in hub.get(conversation_id).events))
    try:
        running = (await file_changes(client, conversation_id)).json()
        turn_id = hub.get(conversation_id).turn_id
        assert (running["turn_id"], running["running"]) == (turn_id, True)
        assert [(f["path"], f["outcome"]) for f in running["files"]] == [("a.md", "remove")]
        assert (await file_changes(client, conversation_id, "bob")).status_code == 404
    finally:
        gate.set()
    await task
    last = (await file_changes(client, conversation_id)).json()
    assert (last["turn_id"], last["running"], last["digest"]) == (
        turn_id,
        False,
        running["digest"],
    )
    await set_project_mode(app, False)
    assert (await file_changes(client, conversation_id)).status_code == 403


# --- Stop and every early end ----------------------------------------------------------


async def test_stop_takes_the_files_back_and_names_them(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    gate = asyncio.Event()
    step(
        fake_openai,
        call("edit_file", EDIT),
        call("write_file", {"path": "a.md", "content": "a\n"}, index=1),
    )
    fake_openai.script_stream(["half", gate, " an answer"])
    task = asyncio.create_task(send(client, conversation_id, "stop me", stream=True))
    await wait_until(lambda: hub.get(conversation_id) is not None)
    await wait_until(lambda: any(e["type"] == "step" for e in hub.get(conversation_id).events))
    plan = await file_of(app, "plan.md")
    new = await file_of(app, "a.md")
    try:
        response = await client.post(f"/api/conversations/{conversation_id}/cancel", headers=ALICE)
        assert response.status_code == 200
    finally:
        gate.set()
    end = sse(await task)[-1]
    assert end == {
        "type": "cancelled",
        "draft": "stop me",
        "steps": 1,
        "files": report(
            undone=[{"file_id": plan, "path": "notes/plan.md"}],
            removed=[{"file_id": new, "path": "a.md"}],
        ),
    }
    assert await content(app, plan) == PLAN.encode()
    assert not await entry_exists(app, "a.md")
    assert await rows(app, conversation_id) == []
    assert await draft_of(app, conversation_id) == "stop me"


END_SETUPS = ("step_limit", "loop_guard", "tool_call_cut_off", "project_mode_off", "upstream")


@pytest.mark.parametrize("end", [*END_SETUPS, "internal"])
@pytest.mark.parametrize("streamed", [True, False])
async def test_every_early_end_takes_the_files_back_and_says_so(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    end: str,
    streamed: bool,
) -> None:
    _, conversation_id = await project_chat(app, client)
    step(fake_openai, call("edit_file", EDIT, call_id="e1"))
    if end == "step_limit":
        await client.put("/api/admin/settings", json={"max_tool_steps": 1}, headers=as_admin())
        step(fake_openai, call("list_files", {}))
    elif end == "loop_guard":
        for n in range(3):
            step(fake_openai, call("list_files", {}, call_id=f"l{n}"))
    elif end == "tool_call_cut_off":
        step(fake_openai, call("list_files", {}), finish_reason="length")
    else:

        async def after_the_write() -> None:
            if end == "project_mode_off":
                await set_project_mode(app, False)
            elif end == "upstream":
                fake_openai.fail_status = 400
            else:

                async def explode(*args: Any, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
                    raise RuntimeError("a fault")
                    yield {}

                monkeypatch.setattr(upstream, "chat_completion_stream", explode)

        after_runner(monkeypatch, after_the_write)
    response = await send(client, conversation_id, "the ask", stream=streamed)
    plan = await file_of(app, "plan.md")
    files = report(undone=[{"file_id": plan, "path": "notes/plan.md"}])
    if streamed:
        terminal = sse(response)[-1]
        assert terminal["type"] == "error"
    else:
        assert response.status_code in (403, 422, 500, 502), response.text
        terminal = response.json()
    assert terminal["files"] == files
    assert terminal["draft"] == "the ask"
    if end in ("step_limit", "loop_guard", "tool_call_cut_off", "project_mode_off"):
        assert "Nothing was kept" not in terminal["detail"]
        assert "The reply's change to “plan.md” was undone" in terminal["detail"]
    assert await content(app, plan) == PLAN.encode()
    assert await rows(app, conversation_id) == []


async def test_a_failed_revert_keeps_the_reply_and_undo_retries_it(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await project_chat(app, client)
    await client.put("/api/admin/settings", json={"max_tool_steps": 1}, headers=as_admin())
    step(fake_openai, call("edit_file", EDIT))
    step(fake_openai, call("list_files", {}))
    real = filestore.revert_turn

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("revert failed")

    monkeypatch.setattr(filestore, "revert_turn", broken)
    terminal = sse(await send(client, conversation_id, "the ask", stream=True))[-1]
    assert terminal["files_pending"] is True and "files" not in terminal
    assert terminal["detail"] == (
        "Stopped: the reply was still using tools after 1 steps, the most allowed. "
        + toolloop.FILES_PENDING
    )
    plan = await file_of(app, "plan.md")
    assert await content(app, plan) == EDITED
    stored = [row["role"] for row in await rows(app, conversation_id)]
    assert stored == ["user", "assistant", "tool"]
    assert await draft_of(app, conversation_id) is None
    monkeypatch.setattr(filestore, "revert_turn", real)
    response = await undo(client, conversation_id)
    assert response.status_code == 200, response.text
    assert response.json()["files"]["undone"] == [{"file_id": plan, "path": "notes/plan.md"}]
    assert await content(app, plan) == PLAN.encode()


async def test_a_stop_landing_as_a_step_commits_still_says_its_files_are_pending(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await project_chat(app, client)
    step(fake_openai, call("edit_file", EDIT))
    answer(fake_openai, "never reached")
    release = turnrun._release_placed

    async def stopped_at_the_commit(*args: Any, **kwargs: Any) -> None:
        # The step's commit has landed; the Stop arrives before its counting.
        await release(*args, **kwargs)
        hub.cancel(conversation_id)
        await asyncio.sleep(0)

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("revert failed")

    monkeypatch.setattr(turnrun, "_release_placed", stopped_at_the_commit)
    monkeypatch.setattr(filestore, "revert_turn", broken)
    terminal = sse(await send(client, conversation_id, "the ask", stream=True))[-1]
    assert terminal["type"] == "cancelled"
    assert terminal["files_pending"] is True and "files" not in terminal
    assert await content(app, await file_of(app, "plan.md")) == EDITED


async def left_unfinished(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, str]:
    """A chat whose last turn edited notes/plan.md and couldn't be taken
    back (its revert failed): ``(project id, conversation id)``."""
    project_id, conversation_id = await project_chat(app, client)
    await leave_unfinished(client, fake_openai, monkeypatch, conversation_id)
    return project_id, conversation_id


async def leave_unfinished(
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    conversation_id: str,
) -> None:
    """``left_unfinished`` in a chat that exists (notes/plan.md as it was)."""
    await client.put("/api/admin/settings", json={"max_tool_steps": 1}, headers=as_admin())
    step(fake_openai, call("edit_file", EDIT))
    step(fake_openai, call("list_files", {}))

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("revert failed")

    with monkeypatch.context() as patched:
        patched.setattr(filestore, "revert_turn", broken)
        assert (await send(client, conversation_id, "left over")).status_code == 422
    await client.put("/api/admin/settings", json={"max_tool_steps": None}, headers=as_admin())


async def test_a_pre_flight_sweep_answers_busy_or_reports_what_it_took_back(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await left_unfinished(app, client, fake_openai, monkeypatch)
    real = turns.sweep_unfinished

    async def failing(*args: Any, **kwargs: Any) -> Any:
        raise aiosqlite.OperationalError("database is locked")

    monkeypatch.setattr(turns, "sweep_unfinished", failing)
    for response in (
        await send(client, conversation_id, "next"),
        await client.post(f"/api/conversations/{conversation_id}/compact", headers=ALICE),
    ):
        assert (response.status_code, response.json()) == (503, {"detail": {"error": "busy"}})
    monkeypatch.setattr(turns, "sweep_unfinished", real)
    answer(fake_openai, "fresh answer")
    events = sse(await send(client, conversation_id, "next", stream=True))
    plan = await file_of(app, "plan.md")
    notice = events[0]
    assert notice["type"] == "notice" and notice["code"] == "earlier_reply_undone"
    assert notice["files"] == report(undone=[{"file_id": plan, "path": "notes/plan.md"}])
    assert notice["detail"] == (
        "Your earlier reply was taken back first. The reply's change to “plan.md” was undone;"
        " the file's History keeps what the reply wrote."
    )
    assert events[-1]["type"] == "done"
    assert await content(app, plan) == PLAN.encode()


async def test_the_buffered_send_carries_the_sweeps_notice(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await left_unfinished(app, client, fake_openai, monkeypatch)
    answer(fake_openai, "ok")
    response = await send(client, conversation_id, "next")
    assert response.status_code == 201, response.text
    (notice,) = [n for n in response.json()["notices"] if n["code"] == "earlier_reply_undone"]
    assert notice["files"]["undone"][0]["path"] == "notes/plan.md"


def earlier_notice(plan: str) -> dict[str, Any]:
    return {
        "code": "earlier_reply_undone",
        "detail": (
            "Your earlier reply was taken back first. The reply's change to “plan.md” was undone;"
            " the file's History keeps what the reply wrote."
        ),
        "files": report(undone=[{"file_id": plan, "path": "notes/plan.md"}]),
    }


@pytest.mark.parametrize(
    "refusal", ["model_unavailable", "reasoning_level", "attachment", "nothing_to_compact"]
)
async def test_a_refusal_after_the_sweep_still_says_what_it_took_back(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    refusal: str,
) -> None:
    _, conversation_id = await left_unfinished(app, client, fake_openai, monkeypatch)
    plan = await file_of(app, "plan.md")
    if refusal == "nothing_to_compact":
        response = await client.post(
            f"/api/conversations/{conversation_id}/compact", headers=ALICE
        )
        expected = (422, {"error": "nothing_to_compact"})
    elif refusal == "model_unavailable":
        await execute(app, "UPDATE model_settings SET enabled = 0")
        response = await send(client, conversation_id, "next")
        expected = (409, {"error": "model_unavailable", "reason": "model_disabled"})
    elif refusal == "reasoning_level":
        response = await send(client, conversation_id, "next", reasoning_level="loud")
        assert response.status_code == 422
        expected = (422, response.json()["detail"])
        assert isinstance(expected[1], str) and expected[1].startswith("reasoning_level must be")
    else:
        response = await send(
            client, conversation_id, "next", attachment_ids=["nope"], stream=True
        )
        expected = (404, "attachment not found")
    assert (response.status_code, response.json()) == (
        expected[0],
        {"detail": expected[1], "notices": [earlier_notice(plan)]},
    )
    assert await content(app, plan) == PLAN.encode()
    assert await rows(app, conversation_id) == []


async def test_a_send_stopped_before_its_notice_still_carries_it(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await left_unfinished(app, client, fake_openai, monkeypatch)
    plan = await file_of(app, "plan.md")

    async def stopped_in_the_queue(generation: Any, *args: Any, **kwargs: Any) -> int:
        hub.cancel(generation.conversation_id)
        await asyncio.sleep(0)
        return 0

    with monkeypatch.context() as patched:
        patched.setattr(turnrun, "_admit", stopped_in_the_queue)
        events = sse(await send(client, conversation_id, "next", stream=True))
    assert [e["type"] for e in events] == ["cancelled"]
    assert events[0]["notices"] == [earlier_notice(plan)]
    assert await content(app, plan) == PLAN.encode()
    # Stopped once the stream has said it: the terminal doesn't say it again.
    await leave_unfinished(client, fake_openai, monkeypatch, conversation_id)
    gate = asyncio.Event()
    fake_openai.script_stream(["half", gate, " an answer"])
    task = asyncio.create_task(send(client, conversation_id, "last", stream=True))
    await wait_until(lambda: hub.get(conversation_id) is not None)
    await wait_until(
        lambda: any(e["type"] == "notice" for e in hub.get(conversation_id).events)
    )
    try:
        stopped = await client.post(f"/api/conversations/{conversation_id}/cancel", headers=ALICE)
        assert stopped.status_code == 200
    finally:
        gate.set()
    events = sse(await task)
    assert events[0]["type"] == "notice" and events[0]["code"] == "earlier_reply_undone"
    assert events[-1]["type"] == "cancelled" and "notices" not in events[-1]


@pytest.mark.parametrize("streamed", [True, False])
async def test_a_send_the_chat_moved_under_still_carries_the_notice(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    streamed: bool,
) -> None:
    _, conversation_id = await left_unfinished(app, client, fake_openai, monkeypatch)
    plan = await file_of(app, "plan.md")
    epochs = iter(range(10))
    monkeypatch.setattr(hub, "epoch", lambda _cid: next(epochs))
    response = await send(client, conversation_id, "next", stream=streamed)
    notices = [earlier_notice(plan)]
    if streamed:
        (end,) = sse(response)
        assert (end["error"], end["notices"]) == ("conversation_changed", notices)
    else:
        assert response.status_code == 409
        assert response.json() == {
            "error": "conversation_changed",
            "draft": "next",
            "notices": notices,
        }


@pytest.mark.parametrize("streamed", [True, False])
async def test_a_send_that_fails_upstream_after_the_sweep_says_it_once(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    streamed: bool,
) -> None:
    _, conversation_id = await left_unfinished(app, client, fake_openai, monkeypatch)
    plan = await file_of(app, "plan.md")
    fake_openai.fail_status = 500
    response = await send(client, conversation_id, "next", stream=streamed)
    if streamed:
        # Said as the first event; the terminal after it doesn't repeat it.
        events = sse(response)
        assert {**events[0]} == {"type": "notice", **earlier_notice(plan)}
        assert events[-1]["type"] == "error" and "notices" not in events[-1]
    else:
        assert response.status_code == 502, response.text
        assert response.json()["notices"] == [earlier_notice(plan)]


async def test_a_chat_delete_takes_back_its_unfinished_turn_under_the_lock(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, conversation_id = await left_unfinished(app, client, fake_openai, monkeypatch)
    # Another chat's finished turn: its change stays as the file's history.
    other = await chat(client, project_id)
    step(fake_openai, call("write_file", {"path": "kept.md", "content": "stays\n"}))
    answer(fake_openai)
    assert (await send(client, other, "keep")).status_code == 201
    locked: list[bool] = []
    real = deletion.delete_chat_rows

    async def watched(conn: aiosqlite.Connection, *args: Any) -> Any:
        locked.append(conn.in_transaction)
        return await real(conn, *args)

    monkeypatch.setattr(deletion, "delete_chat_rows", watched)
    for chat_id in (conversation_id, other):
        response = await client.delete(f"/api/conversations/{chat_id}", headers=ALICE)
        assert response.status_code == 204
    assert locked == [True, True]
    assert await content(app, await file_of(app, "plan.md")) == PLAN.encode()
    assert await content(app, await file_of(app, "kept.md")) == b"stays\n"


# --- what later requests carry of a write --------------------------------------------------


async def test_later_replies_replay_a_stand_in_for_written_content(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    from pdf_fixtures import simple_pdf

    _, conversation_id = await project_chat(
        app, client, files={"doc.pdf": simple_pdf(1), "notes/plan.md": PLAN.encode()}
    )
    fake_openai.strict_replay = True
    first = "".join(f"first part line {n}\n" for n in range(150))
    second = "".join(f"second part line {n}\n" for n in range(150))
    step(fake_openai, call("write_file", {"path": "a.md", "content": first}, call_id="w1"))
    step(fake_openai, call("append_file", {"path": "a.md", "text": second}, call_id="w2"))
    step(
        fake_openai,
        call("edit_file", {"path": "a.md", "old_text": "first part line 7\n", "new_text": "7\n"}),
        call("write_file", {"path": "doc.pdf", "content": first}, index=1, call_id="bad"),
    )
    answer(fake_openai, "written")
    response = await send(client, conversation_id, "write it")
    assert response.status_code == 201, response.text

    def replayed(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {
            tool_call["id"]: json.loads(tool_call["function"]["arguments"])
            for message in body["messages"]
            for tool_call in message.get("tool_calls") or ()
        }

    requests = bodies(fake_openai)
    size_of = tools._size
    first_stand_in = (
        f"[150 lines, {size_of(len(first))}, saved as version 1 of a.md; read_file shows them]"
    )
    assert first_stand_in == (
        "[150 lines, 2.8 KB, saved as version 1 of a.md; read_file shows them]"
    )
    # Within its own reply each part replays as sent.
    assert replayed(requests[1])["w1"]["content"] == first
    last = replayed(requests[3])
    assert last["w1"]["content"] == first
    assert last["w2"]["text"] == second
    assert replayed(requests[3])["bad"]["content"] == first
    # The next turn replays them as stand-ins; a refused write, whose result
    # asks for its content again, and edit_file's texts go as stored.
    answer(fake_openai, "again")
    assert (await send(client, conversation_id, "more")).status_code == 201
    later = replayed(bodies(fake_openai)[-1])
    assert later["w1"]["content"] == first_stand_in
    assert later["w2"]["text"] == (
        f"[150 lines, {size_of(len(second))}, saved as version 2 of a.md; read_file shows them]"
    )
    assert later["bad"]["content"] == first
    edited = next(v for v in later.values() if "old_text" in v)
    assert edited == {"path": "a.md", "old_text": "first part line 7\n", "new_text": "7\n"}
    # What is stored never changes; the detail clips it, the row serves it whole.
    stored = next(row for row in await rows(app, conversation_id) if row["tool_calls"])
    assert json.loads(json.loads(stored["tool_calls"])[0]["arguments"])["content"] == first
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    step_row = next(m for m in detail["messages"] if m["id"] == stored["id"])
    (clipped,) = step_row["tool_calls"]
    assert len(clipped["arguments"]) == tools.TOOL_PREVIEW_CHARS
    assert clipped["arguments_chars"] == len(json.dumps({"path": "a.md", "content": first}))
    whole = await client.get(
        f"/api/conversations/{conversation_id}/messages/{stored['id']}", headers=ALICE
    )
    assert json.loads(whole.json()["tool_calls"][0]["arguments"])["content"] == first
    buffered = next(m for m in response.json()["step_messages"] if m["id"] == stored["id"])
    assert buffered["tool_calls"][0]["arguments_chars"] == clipped["arguments_chars"]


async def test_a_file_written_in_parts_fits_where_its_whole_replay_would_not(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(
        app, client, context_length=16384, max_output_tokens=1024
    )
    parts = [letter * 39 + "\n" for letter in "abcd"]
    step(fake_openai, call("write_file", {"path": "long.md", "content": parts[0] * 1000}))
    for n in range(1, 4):
        more = call("append_file", {"path": "long.md", "text": parts[n] * 1000}, call_id=f"p{n}")
        step(fake_openai, more)
    answer(fake_openai, "all four parts")
    response = await send(client, conversation_id, "write it long")
    assert response.status_code == 201, response.text
    whole = "".join(part * 1000 for part in parts)
    assert await content(app, await file_of(app, "long.md")) == whole.encode()
    # The meter counts the stand-ins, not the parts.
    context = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()[
        "context"
    ]
    assert context["measured"] + context["added_estimate"] < 16384 // 2


async def test_a_big_write_in_a_fairly_full_chat_is_charged_as_it_replays(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(
        app, client, context_length=24576, max_output_tokens=8192
    )
    big = "".join(f"a long line of the report, number {n:04d}\n" for n in range(680))
    assert 7000 > len(big) // 4 > 6000
    step(fake_openai, call("write_file", {"path": "big.md", "content": big}, call_id="w1"))
    answer(fake_openai, "written")
    response = await send(client, conversation_id, "x" * 32000)
    assert response.status_code == 201, response.text
    (result,) = tool_rows(await rows(app, conversation_id))
    assert result["tool_status"] == "ok", result["content"]
    assert await content(app, await file_of(app, "big.md")) == big.encode()


async def test_a_write_that_fails_is_charged_its_whole_replay(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(
        app, client, context_length=24576, max_output_tokens=8192
    )
    big = "".join(f"a long line of the report, number {n:04d}\n" for n in range(300))
    step(
        fake_openai,
        call("write_file", {"path": "../big.md", "content": big}, index=0, call_id="w1"),
        call("list_files", {}, index=1, call_id="l1"),
    )
    answer(fake_openai, "tried")
    fake_openai.strict_replay = True
    response = await send(client, conversation_id, "x" * 37600)
    assert response.status_code == 201, response.text
    failed, listed = tool_rows(await rows(app, conversation_id))
    assert failed["tool_status"] == "error"
    # It replays whole next time (its result asks for the content again), so
    # what is left can't take the listing its stand-in would have left room for.
    assert listed["content"].startswith(tools.NO_ROOM_TEXT), listed["content"]
    last = bodies(fake_openai)[-1]
    (replayed,) = [
        c for m in last["messages"] for c in m.get("tool_calls") or () if c["id"] == "w1"
    ]
    assert json.loads(replayed["function"]["arguments"])["content"] == big


async def test_a_write_refused_for_room_replays_as_not_saved(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(
        app, client, context_length=24576, max_output_tokens=8192
    )
    big = "".join(f"a long line of the report, number {n:04d}\n" for n in range(300))
    step(fake_openai, call("write_file", {"path": "big.md", "content": big}, call_id="w1"))
    answer(fake_openai, "no room")
    response = await send(client, conversation_id, "x" * 51000)
    assert response.status_code == 201, response.text
    (refused,) = tool_rows(await rows(app, conversation_id))
    assert refused["content"].startswith(tools.NO_ROOM_WRITE_TEXT), refused["content"]
    last = bodies(fake_openai)[-1]
    (replayed,) = [c for m in last["messages"] for c in m.get("tool_calls") or ()]
    assert json.loads(replayed["function"]["arguments"]) == {
        "path": "big.md",
        "content": "[300 lines, 11.4 KB; not saved]",
    }


async def test_a_write_call_flattens_without_its_content(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    step(
        fake_openai,
        call("write_file", {"path": "a.md", "content": "SECRET-A\nSECRET-B\n"}),
        call(
            "edit_file",
            {"path": "notes/plan.md", "old_text": "plan line 2\n", "new_text": "two\n"},
            index=1,
        ),
    )
    answer(fake_openai, "wrote")
    assert (await send(client, conversation_id, "one")).status_code == 201
    for n in range(2):
        answer(fake_openai, f"answer {n}")
        await send(client, conversation_id, f"question {n}")
    fake_openai.script("the summary")
    await compact(client, conversation_id)
    request = bodies(fake_openai)[-1]
    flattened = request["messages"][1]["content"]
    assert "[Called write_file on a.md: 2 lines, 18 B]" in flattened
    assert '[Called edit_file on notes/plan.md: replace "plan line 2\\n" with "two\\n"]' in (
        flattened
    )
    assert "SECRET" not in json.dumps(request)
    assert request["messages"][-1]["content"].endswith(compaction.TOOLS_CLAUSE)
    assert "which files were changed and how" in compaction.TOOLS_CLAUSE
    assert "which files were changed and how" in compaction.PICTURES_CLAUSE


async def test_a_chat_that_lost_writes_sends_its_write_turns_as_text(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    fake_openai.strict_replay = True
    step(fake_openai, call("read_file", {"path": "notes/plan.md"}, call_id="r1"))
    answer(fake_openai, "read")
    assert (await send(client, conversation_id, "read")).status_code == 201
    step(fake_openai, call("write_file", {"path": "a.md", "content": "SECRET-W\n"}, call_id="w1"))
    answer(fake_openai, "wrote")
    assert (await send(client, conversation_id, "write")).status_code == 201
    await execute(app, "UPDATE endpoints SET send_include_usage = 0")
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    assert detail["tools"] == tools.definitions()
    assert detail["tools_changed"] == "changed"
    answer(fake_openai, "fine")
    assert (await send(client, conversation_id, "next")).status_code == 201
    request = bodies(fake_openai)[-1]
    assert [d["function"]["name"] for d in request["tools"]] == list(tools.TOOL_NAMES)
    names = [
        tool_call["function"]["name"]
        for message in request["messages"]
        for tool_call in message.get("tool_calls") or ()
    ]
    assert names == ["read_file"]  # the read turn stays structured
    merged = next(m for m in request["messages"] if "[Called write_file" in (m["content"] or ""))
    assert merged["role"] == "assistant" and "SECRET" not in merged["content"]


# --- logs, isolation, the admin's limit ------------------------------------------------------


async def test_logs_carry_no_path_argument_or_content_of_a_write(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, conversation_id = await project_chat(app, client)
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="bungalow")
    step(
        fake_openai,
        call("write_file", {"path": "zq7-dir/zq7-file.md", "content": "ZQ7-CONTENT\n"}),
        call(
            "edit_file",
            {"path": "zq7-dir/zq7-file.md", "old_text": "ZQ7-CONTENT", "new_text": "ZQ7-NEW"},
            index=1,
        ),
    )
    answer(fake_openai, "zq7 done")
    assert (await send(client, conversation_id, "zq7 please")).status_code == 201
    assert (await undo(client, conversation_id)).status_code == 200
    records = [r for r in caplog.records if not r.name.startswith("aiosqlite")]
    messages = [r.getMessage() for r in records]
    for record, text in zip(records, messages, strict=True):
        assert "zq7" not in (text + (record.exc_text or "")).lower(), (record.name, text)
    assert any(
        m.startswith("tool step ") and "names=write_file,edit_file" in m and "changes=3" in m
        for m in messages
    )
    assert any(m.startswith("tool turn ") and "changes=3" in m for m in messages)
    assert any(m.startswith("turn reverted ") and "removed=1" in m for m in messages)
    assert any(m.startswith("undo ") and "files=1" in m for m in messages)


async def test_another_users_files_and_changes_are_out_of_reach(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    theirs = await new_project(client, "bob")
    await upload(client, theirs, b"bob's\n", "secret.md", uid="bob")
    step(fake_openai, call("edit_file", {"path": "secret.md", "old_text": "bob", "new_text": "x"}))
    step(fake_openai, call("write_file", {"path": "secret.md", "content": "alice's\n"}))
    answer(fake_openai)
    assert (await send(client, conversation_id)).status_code == 201
    missing, created = tool_rows(await rows(app, conversation_id))
    assert missing["tool_status"] == "error" and "No “secret.md”" not in missing["content"]
    assert "not found" in missing["tool_summary"]
    assert created["tool_summary"] == "Created secret.md"
    owners = await query(
        app, "SELECT owner_uid, project_id FROM project_entries WHERE name = 'secret.md'"
    )
    assert sorted(owner for owner, _ in owners) == ["alice", "bob"]
    bob_file = next(p for o, p in owners if o == "bob")
    assert bob_file == theirs
    assert (await file_changes(client, conversation_id, "bob")).status_code == 404
    response = await client.post(
        f"/api/conversations/{conversation_id}/undo", headers=as_user("bob") | JSON
    )
    assert response.status_code == 404


async def test_the_change_limit_is_an_admin_setting(
    client: httpx.AsyncClient, tmp_path: Any, fake_openai: FakeOpenAI
) -> None:
    async def put(body: dict[str, Any]) -> httpx.Response:
        return await client.put("/api/admin/settings", json=body, headers=as_admin())

    report_ = (await client.get("/api/admin/settings", headers=as_admin())).json()
    assert report_["limits"]["max_file_changes"] == {
        "value": 32,
        "saved": None,
        "default": 32,
        "floor": 1,
        "ceiling": 200,
        "source": "env",
        "clamped": False,
    }
    for bad in (0, 201, "32", 2.5):
        assert (await put({"max_file_changes": bad})).status_code == 422, bad
    response = await put({"max_file_changes": 200})
    assert response.json()["limits"]["max_file_changes"]["value"] == 200
    assert response.json()["limits"]["max_file_changes"]["source"] == "admin"
    response = await put({"max_file_changes": None})
    assert response.json()["limits"]["max_file_changes"]["value"] == 32
    assert load_settings({"BUNGALOW_MAX_FILE_CHANGES": "7"}).max_file_changes == 7
    assert load_settings({"BUNGALOW_MAX_FILE_CHANGES": ""}).max_file_changes == 32
    async with app_with(tmp_path, fake_openai, max_file_changes=7) as (_, other):
        limits_ = (await other.get("/api/admin/settings", headers=as_admin())).json()["limits"]
        assert limits_["max_file_changes"]["default"] == 7


def test_an_error_body_echoing_a_writes_content_is_blanked() -> None:
    marker = "ZQ7 unique content line"
    arguments = json.dumps({"path": "a.md", "content": marker})
    message = toolloop.step_message(
        "", None, [{"id": "c", "name": "write_file", "arguments": arguments}]
    )
    shape = upstream._scrub_shape([message])
    echo = httpx.Response(400, text=f'{{"error": "bad: {marker}"}}')
    assert marker not in upstream._scrubbed_detail(echo, shape)
    control = httpx.Response(400, text='{"error": "bad request"}')
    assert "bad request" in upstream._scrubbed_detail(control, shape)
