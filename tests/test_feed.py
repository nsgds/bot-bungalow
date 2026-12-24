"""The activity feed (``bungalow.feed``, ``routes.feed``): the stream opens
with the snapshot and follows a person's send (started, ended, the chat's
marks), an automatic turn (who it answers, its project's running line), the
marks of every chat of the project a turn ended in, a project's pauses and
held questions, and the scheduler's queue; the seen mark clears unread on
every stream and never moves ``updated_at``; unread counts replies and mail
after ``seen_at`` (or, never seen, after creation), never a tool call; a
snapshot that finds something changed tells the person's other streams;
another user hears nothing; a stream that falls behind gets ``resync`` and
ends; streams ping while quiet, end at the first ping after Project Mode
goes off, and all end at ``close``."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import app_with, as_user, seed_model, set_project_mode
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from feed_fixtures import open_feed
from mail_fixtures import answer_row, app_db, send_note, send_request, start_turn, step_row
from test_files_upload import new_project
from test_hub_origins import Parked
from test_modes import new_chat
from test_streaming_routes import WAIT_TIMEOUT_S, send

from bungalow import feed as feed_module
from bungalow.feed import chat_marks, feed
from bungalow.streamhub import AUTO, Generation, hub

FOR = {"id": "c-planner", "number": 1, "title": "Planner"}
JSON_ALICE = as_user("alice") | {"Content-Type": "application/json"}


async def ended(generation: Generation) -> None:
    assert generation._task is not None
    await asyncio.wait({generation._task}, timeout=WAIT_TIMEOUT_S)


async def seen(client: httpx.AsyncClient, chat: str, uid: str = "alice") -> httpx.Response:
    return await client.put(f"/api/conversations/{chat}/seen", json={}, headers=as_user(uid))


async def snapshot(client: httpx.AsyncClient, uid: str = "alice") -> dict[str, Any]:
    response = await client.get("/api/projects/activity", headers=as_user(uid))
    assert response.status_code == 200, response.text
    return response.json()


async def one(app: FastAPI, sql: str, *params: Any) -> Any:
    db = await app_db(app)
    try:
        cursor = await db.execute(sql, params)
        row = await cursor.fetchone()
        return tuple(row) if row is not None else None
    finally:
        await db.close()


async def execute(app: FastAPI, sql: str, *params: Any) -> None:
    db = await app_db(app)
    try:
        await db.execute(sql, params)
        await db.commit()
    finally:
        await db.close()


def iso(delta: timedelta = timedelta()) -> str:
    return (datetime.now(UTC) + delta).isoformat()


@pytest.fixture(autouse=True)
async def fresh_feed() -> AsyncIterator[None]:
    yield
    feed.close()
    await feed.settled()


# --- a person's send -----------------------------------------------------------


async def test_the_stream_opens_with_the_snapshot_then_follows_a_send(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project = await new_project(client)
    chat = await new_chat(client, project)
    async with open_feed(app) as stream:
        assert stream.status == 200
        assert stream.response_headers["content-type"].startswith("text/event-stream")
        assert stream.response_headers["cache-control"] == "no-store"
        assert await stream.event() == {"type": "snapshot", "projects": {}, "chats": {}}
        response = await send(client, chat, "hello there")
        assert response.status_code == 201, response.text
        started = await stream.until("turn_started", chat=chat)
        assert {k: v for k, v in started.items() if k not in ("generation_id", "since")} == {
            "type": "turn_started",
            "project": project,
            "chat": chat,
            "origin": "user",
            "kind": "send",
            "title": None,
            "for": None,
            "work": None,
            "reply": None,
            "send_id": None,
        }
        finished = await stream.until("turn_ended", chat=chat)
        assert finished == {
            "type": "turn_ended",
            "project": project,
            "chat": chat,
            "generation_id": started["generation_id"],
            "origin": "user",
            "kind": "send",
            "outcome": "done",
        }
        marks = await stream.until("chat", chat=chat)
        assert marks == {
            "type": "chat",
            "chat": chat,
            "project": project,
            "unread": True,
            "waiting_requests": 0,
            "waiting_answers": 0,
        }
        assert (await snapshot(client))["chats"][chat]["unread"] is True
        assert (await seen(client, chat)).status_code == 200
        assert (await stream.until("chat", chat=chat))["unread"] is False
        assert await snapshot(client) == {"type": "snapshot", "projects": {}, "chats": {}}


async def test_seen_stamps_seen_at_and_never_updated_at(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project = await new_project(client)
    chat = await new_chat(client, project)
    before = await one(app, "SELECT updated_at, seen_at FROM conversations WHERE id = ?", chat)
    response = await seen(client, chat)
    assert response.status_code == 200
    stamped = response.json()["seen_at"]
    after = await one(app, "SELECT updated_at, seen_at FROM conversations WHERE id = ?", chat)
    assert after == (before[0], stamped)
    assert stamped > before[0]
    # Another user's chat is as missing as a deleted one.
    response = await seen(client, chat, uid="bob")
    assert (response.status_code, response.json()) == (404, {"detail": "conversation not found"})
    # A Simple chat is seen while Project Mode is off; a project chat is not.
    simple = await new_chat(client)
    await set_project_mode(app, False)
    assert (await seen(client, simple)).status_code == 200
    assert (await seen(client, chat)).status_code == 403


# --- an automatic turn ---------------------------------------------------------------


async def test_an_automatic_turn_says_whom_it_answers_and_runs_in_its_project(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project = await new_project(client)
    chat = await new_chat(client, project)
    holder = {
        "title": "Researcher",
        "for": FOR,
        "kind": "answering",
        "reply": {"n": 3, "of": 10},
        "targets": ["m"],
    }
    for_kind = {**FOR, "kind": "answering"}
    async with open_feed(app) as stream:
        await stream.until("snapshot")
        parked = Parked()
        generation = hub.start(
            chat, parked, origin=AUTO, uid="alice", project_id=project, holder=holder
        )
        started = await stream.until("turn_started", chat=chat)
        assert (started["origin"], started["for"], started["work"], started["reply"]) == (
            AUTO,
            for_kind,
            "answering",
            {"n": 3, "of": 10},
        )
        assert started["title"] == "Researcher"
        assert "targets" not in started
        state = await snapshot(client)
        assert state["projects"][project] == {
            "running": {
                "chat": chat,
                "title": "Researcher",
                "generation_id": generation.id,
                "for": for_kind,
                "work": "answering",
                "reply": {"n": 3, "of": 10},
                "since": generation.started_at.isoformat(),
            },
            "queued": 0,
            "cause": None,
            "auto_paused": None,
            "paused": [],
            "needs_you": 0,
            "key_until": None,
        }
        assert state["chats"][chat] == {
            "project": project,
            "busy": AUTO,
            "generation_id": generation.id,
            "kind": "send",
            "for": for_kind,
            "work": "answering",
            "since": generation.started_at.isoformat(),
            "unread": False,
            "waiting_requests": 0,
            "waiting_answers": 0,
        }
        parked.release.set()
        await ended(generation)
        finished = await stream.until("turn_ended", chat=chat)
        assert (finished["origin"], finished["outcome"]) == (AUTO, "done")
    assert await snapshot(client) == {"type": "snapshot", "projects": {}, "chats": {}}


async def test_a_turn_ending_refreshes_every_chat_of_its_project(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project = await new_project(client)
    asker, answerer = await new_chat(client, project), await new_chat(client, project)
    async with open_feed(app) as stream:
        await stream.until("snapshot")
        db = await app_db(app)
        try:
            # What a landing in the asker queued for the answerer.
            await send_request(db, asker, answerer, "what grows here?")
        finally:
            await db.close()
        parked = Parked()
        generation = hub.start(asker, parked, uid="alice", project_id=project)
        parked.release.set()
        await ended(generation)
        await stream.until("turn_ended", chat=asker)
        marks = await stream.until("chat", chat=answerer)
        assert (marks["unread"], marks["waiting_requests"], marks["waiting_answers"]) == (
            True,
            1,
            0,
        )


# --- unread ------------------------------------------------------------------------


async def test_unread_is_a_reply_or_mail_after_seen_never_a_tool_call(app: FastAPI) -> None:
    db = await app_db(app)
    try:
        from mail_fixtures import new_chat as chat_row
        from mail_fixtures import new_project as project_row

        project = await project_row(db)
        replied, tools_only, mailed, future, never = [
            await chat_row(db, project, title) for title in ("A", "B", "C", "D", "E")
        ]
        past = iso(timedelta(minutes=-5))
        for chat in (replied, tools_only, mailed):
            await db.execute("UPDATE conversations SET seen_at = ? WHERE id = ?", (past, chat))
        await db.execute(
            "UPDATE conversations SET seen_at = ? WHERE id = ?", (iso(timedelta(days=1)), future)
        )
        await db.execute(
            "UPDATE conversations SET created_at = ? WHERE id = ?", (iso(timedelta(days=1)), never)
        )
        await db.commit()
        turn = await start_turn(db, replied)
        await answer_row(db, replied, turn)
        turn = await start_turn(db, tools_only)
        await step_row(db, tools_only, turn)
        await send_note(db, replied, mailed, "a note for C")
        turn = await start_turn(db, future)
        await answer_row(db, future, turn)
        turn = await start_turn(db, never)
        await answer_row(db, never, turn)
        marks = await chat_marks(db, "alice", projects=[project])
    finally:
        await db.close()
    assert {chat: found["unread"] for chat, found in marks.items()} == {
        replied: True,
        tools_only: False,
        mailed: True,
        future: False,
        never: False,  # never seen: only what came after its creation
    }
    assert all(found["project"] == project for found in marks.values())


async def test_a_snapshot_that_finds_a_change_tells_the_persons_other_streams(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project = await new_project(client)
    chat = await new_chat(client, project)
    async with open_feed(app) as first:
        await first.until("snapshot")
        db = await app_db(app)
        try:
            await answer_row(db, chat, await start_turn(db, chat))  # nothing published it
        finally:
            await db.close()
        async with open_feed(app) as second:
            state = await second.until("snapshot")
            assert state["chats"][chat]["unread"] is True
        assert (await first.until("chat", chat=chat))["unread"] is True


# --- pauses, held questions, the queue ------------------------------------------------


async def test_a_projects_pauses_and_held_questions_reach_the_feed(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project = await new_project(client)
    asker, answerer = await new_chat(client, project), await new_chat(client, project)
    db = await app_db(app)
    try:
        inserted, _ = await send_request(db, asker, answerer, "can you?")
    finally:
        await db.close()
    async with open_feed(app) as stream:
        await stream.until("snapshot")
        await execute(app, "UPDATE projects SET auto_paused = 'stopped' WHERE id = ?", project)
        await execute(
            app,
            "INSERT INTO mail_chains (id, project_id, owner_uid, first_words, created_at, used,"
            " seconds, paused, banner_hidden_at) VALUES ('ch', ?, 'alice', 'Plan it', ?, 10,"
            " 700, 'budget', ?)",
            project,
            iso(),
            iso(),
        )
        await execute(
            app, "UPDATE mail SET hold = 'failed:model_unavailable' WHERE id = ?", inserted.id
        )
        feed.refresh_project("alice", project)
        paused = [
            {
                "chain": "ch",
                "reason": "budget",
                "first_words": "Plan it",
                "used": 10,
                "budget": 10,
                "changes": 0,
                "changes_allowed": 32,
                "seconds": 700,
                "hidden": True,
                "more": 10,  # what Allow adds: the replies limit in force
            }
        ]
        event = await stream.until("project", project=project)
        assert event == {
            "type": "project",
            "project": project,
            "auto_paused": "stopped",
            "paused": paused,
            "needs_you": 1,
            "key_until": None,
        }
        assert (await snapshot(client))["projects"][project] == {
            "running": None,
            "queued": 0,
            "cause": None,
            "auto_paused": "stopped",
            "paused": paused,
            "needs_you": 1,
            "key_until": None,
        }
        await execute(app, "UPDATE projects SET auto_paused = NULL WHERE id = ?", project)
        await execute(app, "UPDATE mail_chains SET paused = NULL")
        await execute(app, "UPDATE mail SET hold = NULL")
        feed.refresh_project("alice", project)
        event = await stream.until("project", project=project)
        assert (event["auto_paused"], event["paused"], event["needs_you"]) == (None, [], 0)


async def test_the_schedulers_queue_reaches_the_feed_when_it_changes(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project = await new_project(client)
    async with open_feed(app) as stream:
        await stream.until("snapshot")
        feed.set_queue("alice", project, 2, "project")
        feed.set_queue("alice", project, 2, "project")  # unchanged: nothing sent
        feed.set_queue("alice", project, 1, "server")
        assert await stream.event() == {
            "type": "queue",
            "project": project,
            "queued": 2,
            "cause": "project",
        }
        assert (await stream.event())["cause"] == "server"
        state = (await snapshot(client))["projects"][project]
        assert (state["queued"], state["cause"]) == (1, "server")
        feed.set_queue("alice", project, 0, "server")
        assert await stream.event() == {
            "type": "queue",
            "project": project,
            "queued": 0,
            "cause": None,
        }
        assert project not in (await snapshot(client))["projects"]
        feed.set_queue("alice", project, 3, "held")
        assert await stream.event() == {
            "type": "queue",
            "project": project,
            "queued": 3,
            "cause": "held",
        }
        state = (await snapshot(client))["projects"][project]
        assert (state["queued"], state["cause"]) == (3, "held")
    with pytest.raises(ValueError):
        feed.set_queue("alice", project, 1, "elsewhere")


async def test_a_files_change_is_said_to_the_owner(app: FastAPI, client: httpx.AsyncClient) -> None:
    project = await new_project(client)
    async with open_feed(app) as stream:
        await stream.until("snapshot")
        feed.files_changed("bob", project)
        feed.files_changed("alice", project)
        assert await stream.event() == {"type": "files", "project": project}


# --- isolation, overflow, pings, shutdown -------------------------------------------


async def test_another_user_hears_nothing_of_it(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    project = await new_project(client)
    chat = await new_chat(client, project)
    theirs = await new_project(client, uid="bob")
    async with open_feed(app) as alice, open_feed(app, uid="bob") as bob:
        await alice.until("snapshot")
        await bob.until("snapshot")
        parked = Parked()
        generation = hub.start(chat, parked, origin=AUTO, uid="alice", project_id=project)
        await alice.until("turn_started", chat=chat)
        assert (await snapshot(client, uid="bob")) == {
            "type": "snapshot",
            "projects": {},
            "chats": {},
        }
        parked.release.set()
        await ended(generation)
        await alice.until("turn_ended", chat=chat)
        feed.set_queue("bob", theirs, 1, "server")
        # The first thing bob hears is his own.
        assert await bob.event() == {
            "type": "queue",
            "project": theirs,
            "queued": 1,
            "cause": "server",
        }


async def test_a_stream_that_falls_behind_gets_resync_and_ends(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(feed_module, "QUEUE_MAX", 3)
    async with open_feed(app) as stream:
        await stream.until("snapshot")
        for n in range(5):
            feed.publish("alice", {"type": "queue", "project": "p", "queued": n, "cause": None})
        assert await stream.event() == {"type": "resync"}
        assert await stream.event() is None
        assert not feed.listening("alice")


async def test_streams_ping_while_quiet_and_end_after_project_mode_goes_off(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(feed_module, "PING_S", 0.05)
    async with open_feed(app) as stream:
        await stream.until("snapshot")
        assert await stream.raw() == ": ping"
        await set_project_mode(app, False)
        assert await stream.event() is None
    async with open_feed(app) as refused:
        assert refused.status == 403


async def test_close_ends_every_stream(app: FastAPI) -> None:
    async with open_feed(app) as alice, open_feed(app, uid="bob") as bob:
        await alice.until("snapshot")
        await bob.until("snapshot")
        feed.close()
        assert await alice.event() is None
        assert await bob.event() is None
    async with open_feed(app) as again:
        assert (await again.event())["type"] == "snapshot"


async def test_the_feed_is_only_for_a_known_person(app: FastAPI) -> None:
    from feed_fixtures import FeedStream

    async with FeedStream(app, {}) as anonymous:
        assert anonymous.status == 401


# --- what else moves marks: a turn's start, Undo, deletes -----------------------------


async def test_a_first_snapshot_bigger_than_the_queue_never_resyncs_its_own_stream(
    app: FastAPI,
) -> None:
    db = await app_db(app)
    try:
        from mail_fixtures import new_chat as chat_row
        from mail_fixtures import new_project as project_row

        project = await project_row(db)
        past = iso(timedelta(minutes=-5))
        for n in range(feed_module.QUEUE_MAX + 44):
            chat = await chat_row(db, project, f"Chat {n}")
            await db.execute("UPDATE conversations SET seen_at = ? WHERE id = ?", (past, chat))
            await answer_row(db, chat, await start_turn(db, chat))
        await db.commit()
    finally:
        await db.close()
    for _ in range(2):  # the second connects with nothing remembered, as the first did
        async with open_feed(app) as stream:
            first = await stream.event()
            assert first is not None and first["type"] == "snapshot"
            assert len(first["chats"]) == feed_module.QUEUE_MAX + 44
            with pytest.raises(TimeoutError):
                await stream.event(timeout=0.3)


async def test_a_kept_end_leaves_its_chat_unread_as_an_answer_does(app: FastAPI) -> None:
    db = await app_db(app)
    try:
        from mail_fixtures import new_chat as chat_row
        from mail_fixtures import new_project as project_row

        project = await project_row(db)
        kept, running = [await chat_row(db, project, t) for t in ("Kept", "Running")]
        past = iso(timedelta(minutes=-5))
        for chat in (kept, running):
            await db.execute("UPDATE conversations SET seen_at = ? WHERE id = ?", (past, chat))
            await step_row(db, chat, await start_turn(db, chat))
        # The change limit's kept end marks its last row.
        await db.execute(
            "UPDATE messages SET turn_end = 'changes_limit' WHERE conversation_id = ?"
            " AND role = 'assistant'",
            (kept,),
        )
        await db.commit()
        marks = await chat_marks(db, "alice", projects=[project])
    finally:
        await db.close()
    assert (marks[kept]["unread"], marks[running]["unread"]) == (True, False)


async def test_a_turn_taking_its_question_up_clears_the_waiting_count_as_it_starts(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: Any
) -> None:
    from test_answering import ask
    from test_messaging import garden

    planner, researcher = await garden(app, client, "Planner", "Researcher")
    asked = await ask(client, fake_openai, planner, "#2", "Year?")
    async with open_feed(app) as stream:
        state = await stream.until("snapshot")
        assert state["chats"][researcher]["waiting_requests"] == 1
        gate = asyncio.Event()
        fake_openai.script_stream(["By hand", gate, " done"])
        by_hand = asyncio.create_task(send(client, researcher, "", carry=[asked["id"]]))
        marks = await stream.until("chat", chat=researcher)
        assert marks["waiting_requests"] == 0
        running = hub.get(researcher)
        assert running is not None and not running.done  # not waiting for its end
        gate.set()
        assert (await by_hand).status_code == 201


async def test_an_undo_refreshes_the_marks_of_the_chats_its_mail_reached(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: Any
) -> None:
    from test_answering import ask
    from test_messaging import garden

    planner, researcher = await garden(app, client, "Planner", "Researcher")
    await ask(client, fake_openai, planner, "#2", "Year?")
    async with open_feed(app) as stream:
        state = await stream.until("snapshot")
        assert state["chats"][researcher]["waiting_requests"] == 1
        undone = await client.post(
            f"/api/conversations/{planner}/undo", json={}, headers=as_user("alice")
        )
        assert undone.status_code == 200, undone.text
        marks = await stream.until("chat", chat=researcher)
        assert marks["waiting_requests"] == 0


async def test_deleting_a_chat_says_it_went_and_refreshes_the_others(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: Any
) -> None:
    from test_answering import ask
    from test_messaging import garden

    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    await ask(client, fake_openai, planner, "#2", "Year?")
    await ask(client, fake_openai, critic, "#2", "Month?")
    async with open_feed(app) as stream:
        await stream.until("snapshot")
        # The asker goes: its question to Researcher is withdrawn.
        gone = await client.delete(f"/api/conversations/{planner}", headers=JSON_ALICE)
        assert gone.status_code == 204
        went = await stream.until("chat", chat=planner)
        assert (went["unread"], went["waiting_requests"], went["waiting_answers"]) == (
            False,
            0,
            0,
        )
        assert (await stream.until("chat", chat=researcher))["waiting_requests"] == 1
        # The answerer goes: Critic is told, and it waits for Critic's next message.
        gone = await client.delete(f"/api/conversations/{researcher}", headers=JSON_ALICE)
        assert gone.status_code == 204
        told = await stream.until("chat", chat=critic)
        assert (told["unread"], told["waiting_answers"]) == (True, 1)


async def test_deleting_a_project_takes_its_pauses_and_held_questions_off_the_feed(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project = await new_project(client)
    asker, answerer = await new_chat(client, project), await new_chat(client, project)
    db = await app_db(app)
    try:
        inserted, _ = await send_request(db, asker, answerer, "can you?")
    finally:
        await db.close()
    await execute(app, "UPDATE projects SET auto_paused = 'stopped' WHERE id = ?", project)
    await execute(app, "UPDATE mail SET hold = 'failed:stopped' WHERE id = ?", inserted.id)
    async with open_feed(app) as stream:
        state = await stream.until("snapshot")
        assert state["projects"][project]["auto_paused"] == "stopped"
        assert state["projects"][project]["needs_you"] == 1
        gone = await client.delete(f"/api/projects/{project}", headers=JSON_ALICE)
        assert gone.status_code == 204
        went = await stream.until("chat", chat=answerer)
        assert went["waiting_requests"] == 0
        cleared = await stream.until("project", project=project)
        assert cleared == {
            "type": "project",
            "project": project,
            "auto_paused": None,
            "paused": [],
            "needs_you": 0,
            "key_until": None,
        }


async def test_a_question_given_up_after_it_was_taken_up_still_needs_the_person(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project = await new_project(client)
    asker, answerer = await new_chat(client, project), await new_chat(client, project)
    db = await app_db(app)
    try:
        inserted, _ = await send_request(db, asker, answerer, "can you?")
    finally:
        await db.close()
    # Taken up by a turn that asked on, then given up: still read, held.
    await execute(
        app, "UPDATE mail SET state = 'read', hold = 'failed:stopped' WHERE id = ?", inserted.id
    )
    state = await snapshot(client)
    assert state["projects"][project]["needs_you"] == 1


async def test_a_run_paused_at_its_shared_changes_says_what_allow_adds(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    project = await new_project(client)
    await execute(
        app,
        "INSERT INTO mail_chains (id, project_id, owner_uid, first_words, created_at, changes,"
        " paused) VALUES ('ch', ?, 'alice', 'Tidy up', ?, 32, 'changes')",
        project,
        iso(),
    )
    await execute(
        app,
        "INSERT INTO mail_chains (id, project_id, owner_uid, first_words, created_at, paused)"
        " VALUES ('ch2', ?, 'alice', 'Later', ?, 'restart')",
        project,
        iso(),
    )
    paused = (await snapshot(client))["projects"][project]["paused"]
    assert [(p["chain"], p["reason"], p["more"]) for p in paused] == [
        ("ch", "changes", 32),  # one reply's file changes, the limit in force
        ("ch2", "restart", None),  # Resume lifts it: nothing to add
    ]


async def test_shutdown_waits_for_a_re_read_under_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Left behind, its database thread would report to a loop that is gone."""
    entered, finished = asyncio.Event(), []
    real = feed_module.chat_marks

    async def slow(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        await asyncio.sleep(0.1)
        found = await real(*args, **kwargs)
        finished.append(True)
        return found

    async with app_with(tmp_path, FakeOpenAI(models=["test-model"])) as (app, client):
        project = await new_project(client)
        async with open_feed(app) as stream:
            assert (await stream.event())["type"] == "snapshot"
            monkeypatch.setattr(feed_module, "chat_marks", slow)
            feed.refresh("alice", project_id=project)
            await asyncio.wait_for(entered.wait(), 5)
    assert finished == [True]
    assert not feed._workers
