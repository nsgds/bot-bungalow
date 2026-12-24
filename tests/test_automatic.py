"""Automatic replies between the chats of a project, through the real
routes, the scheduler and the in-process fake upstream: a question to a
chat starts its answer at once, and the answer starts the asker's re-run;
nested and mutual questions; the hop budget and the shared file changes —
which an automatic reply's proposals spend, as it carries another chat's
words and so changes no file itself — each pausing its run of replies with
Allow; the person's Stop giving up (the
asker told at once, the question held for a hand answer), before and after
the turn starts; the project-wide Stop and Resume; a restart and Project
Mode off pausing everything; the person's send first; one per project and
the server's cap, in turn; the cap at 0 holding everything while the
running reply finishes and the person answers and sends by hand; Undo of an
automatic answer; deletes mid-run.
Every scenario ends on the invariant: no delivered piece is left that no
turn will land or take back."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from automatic_fixtures import (
    ANSWERED,
    ASKED,
    FAILED,
    ParkedProbe,
    RoutedFake,
    automatic_app,
    chains,
    pieces,
    quiet,
    running_in,
    turn_rows,
)
from conftest import app_with, as_admin, as_user, seed_model
from fastapi import FastAPI
from test_answering import ask
from test_files_upload import execute, new_project, query
from test_messaging import detail, garden, pass_note, small_chat
from test_tool_loop import ALICE, answer, bodies, call, send, step, wait_until

from bungalow import turnrun
from bungalow.streamhub import hub

App = tuple[FastAPI, httpx.AsyncClient]


@pytest.fixture
def fake_openai() -> RoutedFake:
    return RoutedFake(models=["test-model"])


@pytest.fixture
async def automatic(
    tmp_path: Path, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[App]:
    async with automatic_app(tmp_path, fake_openai, monkeypatch) as running:
        yield running


def last_user(body: dict[str, Any]) -> str:
    return next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")


async def stop(client: httpx.AsyncClient, chat: str) -> httpx.Response:
    """The person's Stop of the automatic reply running in ``chat``, named
    as the page names it (an unnamed Stop never reaches one)."""
    running = hub.get(chat)
    assert running is not None
    return await client.post(
        f"/api/conversations/{chat}/cancel", json={"generation_id": running.id}, headers=ALICE
    )


# --- the round trip -----------------------------------------------------------------


async def test_a_question_is_answered_at_once_and_the_answer_starts_the_askers_rerun(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    fake_openai.route(ASKED, ["In 1999."])
    fake_openai.route(ANSWERED, ["Thanks: 1999 it is."])
    asked = await ask(client, fake_openai, planner, "#2", "What year was it?")
    await quiet(app)
    request, reply = await pieces(app)
    assert (request["id"], request["state"]) == (asked["id"], "answered")
    assert (reply["kind"], reply["state"], reply["text"]) == ("answer", "read", "In 1999.")
    # Researcher's automatic turn: an empty start row that says no one typed it.
    rows = await turn_rows(app, researcher)
    assert [(r["role"], r["origin"], r["content"]) for r in rows] == [
        ("user", "auto", ""),
        ("assistant", None, "In 1999."),
    ]
    answering = next(b for b in bodies(fake_openai) if ASKED in last_user(b))
    assert last_user(answering).endswith(
        "[No message from the user in this turn. Answer Planner's request"
        f" R{request['number']} above now: write your answer as your reply; it goes back to"
        " Planner automatically.]"
    )
    # Planner carries on from the answer, in a turn of its own.
    planner_rows = await turn_rows(app, planner)
    assert [(r["role"], r["origin"]) for r in planner_rows][-2:] == [
        ("user", "auto"),
        ("assistant", None),
    ]
    assert planner_rows[-1]["content"] == "Thanks: 1999 it is."
    continuing = next(b for b in bodies(fake_openai) if ANSWERED in last_user(b))
    assert last_user(continuing).endswith("[No message from the user in this turn.]")
    # One run of replies, charged twice; the draft and the title untouched.
    (chain,) = await chains(app)
    assert (chain["first_words"], chain["used"], chain["budget"], chain["paused"]) == (
        "ask them",
        2,
        10,
        None,
    )
    assert chain["requests"] == 2
    assert rows[0]["chain_id"] == chain["id"] == planner_rows[-2]["chain_id"]
    shown = await detail(client, researcher)
    assert shown["title"] == "Researcher" and shown["draft"] is None
    assert shown["messages"][0]["origin"] == "auto"


async def test_two_hops_finish_well_under_a_second(automatic: App, fake_openai: RoutedFake) -> None:
    app, client = automatic
    planner, _ = await garden(app, client, "Planner", "Researcher")
    fake_openai.route(ASKED, ["Yes."])
    fake_openai.route(ANSWERED, ["Good."])
    await ask(client, fake_openai, planner, "#2", "Ready?")
    started = asyncio.get_running_loop().time()
    await quiet(app)
    # The wakes (a landing, a slot freed, the grace's end), never the tick.
    assert asyncio.get_running_loop().time() - started < 1.0
    assert [c["used"] for c in await chains(app)] == [2]


async def test_answers_that_arrive_before_the_rerun_starts_fold_into_one(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    fake_openai.route(ASKED, ["Blue."])
    fake_openai.route(ASKED, ["Green."])
    fake_openai.route(ANSWERED, ["Blue and green, then."])
    step(
        fake_openai,
        call("send_message", {"to": "#2", "text": "Colour?", "wants_reply": True}, call_id="m1"),
        call(
            "send_message",
            {"to": "#3", "text": "Colour?", "wants_reply": True},
            index=1,
            call_id="m2",
        ),
    )
    answer(fake_openai, "asked both")
    assert (await send(client, planner, "ask both")).status_code == 201
    await quiet(app)
    reruns = [b for b in bodies(fake_openai) if ANSWERED in last_user(b)]
    assert len(reruns) == 1
    assert last_user(reruns[0]).count(ANSWERED) == 2
    kinds = [(p["kind"], p["state"]) for p in await pieces(app)]
    assert kinds == [
        ("request", "answered"),
        ("request", "answered"),
        ("answer", "read"),
        ("answer", "read"),
    ]
    assert [c["used"] for c in await chains(app)] == [3]
    assert researcher != critic


async def test_a_nested_question_is_answered_before_the_outer_one(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    # Researcher, answering Planner, asks Critic first; Critic answers; the
    # answer starts Researcher's re-run, which answers Planner; Planner goes on.
    check = call("send_message", {"to": "#3", "text": "Check?", "wants_reply": True}, call_id="n1")
    fake_openai.route(
        "Answer Planner's request", [{"tool_calls": [check]}], finish_reason="tool_calls"
    )
    fake_openai.route("Answer Planner's request", ["Asked Critic; will answer when it replies."])
    fake_openai.route("Answer Researcher's request", ["Checked: fine."])
    fake_openai.route("with what has arrived above", ["Critic says fine, so: yes."])
    fake_openai.route(ANSWERED, ["Great."])
    outer = await ask(client, fake_openai, planner, "#2", "Is it fine?")
    await quiet(app)
    found = {p["id"]: p for p in await pieces(app)}
    assert found[outer["id"]]["state"] == "answered"
    answers = [p for p in found.values() if p["kind"] == "answer"]
    assert sorted(p["text"] for p in answers) == ["Checked: fine.", "Critic says fine, so: yes."]
    assert all(p["state"] == "read" for p in answers)
    # Four automatic turns on the one run of replies.
    (chain,) = await chains(app)
    assert chain["used"] == 4
    researcher_rows = await turn_rows(app, researcher)
    assert [r["origin"] for r in researcher_rows if r["role"] == "user"] == ["auto", "auto"]
    assert critic


async def test_two_chats_asking_each_other_both_get_answers(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    fake_openai.route("Answer Planner's request", ["From Researcher."])
    fake_openai.route("Answer Researcher's request", ["From Planner."])
    fake_openai.route(ANSWERED, ["Noted."])
    fake_openai.route(ANSWERED, ["Noted too."])
    await ask(client, fake_openai, planner, "#2", "Yours?")
    await quiet(app)
    await ask(client, fake_openai, researcher, "#1", "And yours?")
    await quiet(app)
    requests = [p for p in await pieces(app) if p["kind"] == "request"]
    assert [p["state"] for p in requests] == ["answered", "answered"]
    assert sorted(c["used"] for c in await chains(app)) == [2, 2]


async def test_a_question_to_a_busy_chat_waits_for_its_turn_to_end(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    gate = asyncio.Event()
    fake_openai.route("working on my own", ["busy", gate, " done"])
    busy = asyncio.create_task(send(client, researcher, "working on my own"))
    await wait_until(lambda: hub.get(researcher) is not None)
    fake_openai.route(ASKED, ["Now I can answer."])
    fake_openai.route(ANSWERED, ["Thanks."])
    await ask(client, fake_openai, planner, "#2", "When you can?")
    await asyncio.sleep(0.1)
    (request,) = [p for p in await pieces(app) if p["kind"] == "request"]
    assert request["state"] == "queued"
    assert (await detail(client, researcher))["automatic"] == {"queued": True, "cause": None}
    gate.set()
    assert (await busy).status_code == 201
    await quiet(app)
    assert [p["state"] for p in await pieces(app)] == ["answered", "read"]


# --- Stop gives up; the person comes first --------------------------------------------


async def test_a_stop_gives_up_the_asker_told_at_once_and_the_question_held_for_a_hand_answer(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Let me think", gate, " never sent"])
    fake_openai.route(FAILED, ["Researcher couldn't answer; I'll go on without it."])
    asked = await ask(client, fake_openai, planner, "#2", "What year?")
    generation = await running_in(researcher)
    await wait_until(lambda: generation.turn_id is not None)
    shown = await detail(client, researcher)
    assert (shown["generating_kind"], shown["generation_id"]) == ("automatic", generation.id)
    assert shown["generating_for"] == {
        "id": planner,
        "number": 1,
        "title": "Planner",
        "kind": "answering",
    }
    assert [(m["role"], m["origin"]) for m in shown["messages"]] == [("user", "auto")]
    stopped = await client.post(
        f"/api/conversations/{researcher}/cancel",
        json={"generation_id": generation.id},
        headers=ALICE,
    )
    assert stopped.status_code == 200, stopped.text
    gate.set()
    await quiet(app)
    events = generation.events
    assert events[-1]["type"] == "cancelled" and events[-1]["outcome"] == "gave_up"
    assert "draft" not in events[-1]
    request, notice = await pieces(app)
    assert (request["id"], request["state"], request["hold"]) == (
        asked["id"],
        "queued",
        "failed:stopped",
    )
    assert (notice["kind"], notice["reason"], notice["recipient_id"]) == (
        "notice",
        "failed:stopped",
        planner,
    )
    # Told at once, and carrying on: Planner's re-run read the notice.
    assert notice["state"] == "read"
    carried_on = next(b for b in bodies(fake_openai) if FAILED in last_user(b))
    assert "Researcher couldn't answer — the user stopped it" in last_user(carried_on)
    # Nothing of the answer stays; the question waits for a hand answer.
    after = await detail(client, researcher)
    assert after["messages"] == [] and after["draft"] is None
    assert [(p["id"], p["hold"]) for p in after["inbox"]] == [(asked["id"], "failed:stopped")]
    (chain,) = await chains(app)
    assert (chain["used"], chain["paused"]) == (1, None)  # Planner's re-run; nothing paused
    # A hand answer later still reaches the asker, as a later answer.
    fake_openai.route(ANSWERED, ["A late answer, thanks."])
    answer(fake_openai, "It was 1999.")
    late = await send(client, researcher, "", carry=[asked["id"]])
    assert late.status_code == 201, late.text
    await quiet(app)
    assert [p["kind"] for p in await pieces(app)] == ["request", "notice", "answer"]


async def test_a_stop_before_the_turn_starts_gives_up_too(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    probe = ParkedProbe(monkeypatch, researcher)
    fake_openai.route(FAILED, ["Going on without it."])
    asked = await ask(client, fake_openai, planner, "#2", "Anything?")
    await asyncio.wait_for(probe.entered.wait(), 5)
    stopped = await client.post(f"/api/conversations/{researcher}/cancel", json={}, headers=ALICE)
    assert stopped.status_code == 200, stopped.text
    probe.release.set()
    await quiet(app)
    request, notice = await pieces(app)
    assert (request["id"], request["state"], request["hold"]) == (
        asked["id"],
        "queued",
        "failed:stopped",
    )
    assert (notice["reason"], notice["state"]) == ("failed:stopped", "read")
    assert await turn_rows(app, researcher) == []
    assert not any(ASKED in last_user(b) for b in bodies(fake_openai))


async def test_a_persons_send_stops_an_automatic_preflight_and_it_is_answered_after(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    probe = ParkedProbe(monkeypatch, researcher)
    fake_openai.route("mine first", ["Yours first."])
    fake_openai.route(ASKED, ["Answered after."])
    fake_openai.route(ANSWERED, ["Thanks."])
    await ask(client, fake_openai, planner, "#2", "When free?")
    await asyncio.wait_for(probe.entered.wait(), 5)
    mine = await send(client, researcher, "mine first")
    assert mine.status_code == 201, mine.text
    probe.release.set()
    await quiet(app)
    rows = await turn_rows(app, researcher)
    assert [(r["role"], r["origin"], r["content"]) for r in rows] == [
        ("user", None, "mine first"),
        ("assistant", None, "Yours first."),
        ("user", "auto", ""),
        ("assistant", None, "Answered after."),
    ]
    # Put back, not paused, not charged for the stopped pre-flight.
    (chain,) = await chains(app)
    assert (chain["used"], chain["paused"]) == (2, None)


async def test_a_send_into_a_chat_an_automatic_answer_holds_is_automatic_busy(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Working", gate, " on it."])
    fake_openai.route(ANSWERED, ["Thanks."])
    await ask(client, fake_openai, planner, "#2", "Long one?")
    generation = await running_in(researcher)
    await wait_until(lambda: generation.turn_id is not None)
    refused = await send(client, researcher, "let me in")
    assert refused.status_code == 409
    assert refused.json()["detail"] == {
        "error": "automatic_busy",
        "generation_id": generation.id,
        "for": {"id": planner, "number": 1, "title": "Planner", "kind": "answering"},
        "work": "answering",
    }
    assert (await detail(client, researcher))["draft"] is None
    gate.set()
    await quiet(app)
    assert [p["state"] for p in await pieces(app)] == ["answered", "read"]


# --- the project-wide Stop, failures ------------------------------------------------------


async def test_the_project_stop_gives_up_the_running_answer_and_holds_the_rest_until_resume(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = (await detail(client, planner))["project"]["id"]
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Thinking", gate, " never"])
    fake_openai.route(FAILED, ["Carrying on."])
    await ask(client, fake_openai, planner, "#2", "First?")
    generation = await running_in(researcher)
    await wait_until(lambda: generation.turn_id is not None)
    stopped = await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    assert stopped.status_code == 200, stopped.text
    assert stopped.json() == {"auto_paused": "stopped", "stopped": [generation.id]}
    gate.set()
    await quiet(app)
    request, notice = await pieces(app)
    assert (request["state"], request["hold"]) == ("queued", "failed:stopped")
    # The asker is told, but nothing automatic runs until Resume.
    assert (notice["state"], notice["hold"]) == ("queued", None)
    assert not any(FAILED in last_user(b) for b in bodies(fake_openai))
    resumed = await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    assert resumed.status_code == 200 and resumed.json()["auto_paused"] is None
    await quiet(app)
    assert (await pieces(app))[1]["state"] == "read"
    assert any(FAILED in last_user(b) for b in bodies(fake_openai))


async def test_a_model_down_fails_the_question_and_the_asker_carries_on(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    (planner,) = await garden(app, client, "Planner")
    researcher = await small_chat(app, client, fake_openai, planner)
    fake_openai.models.remove("small-model")  # the row stays; the endpoint no longer lists it
    fake_openai.route(FAILED, ["Without Researcher, then."])
    asked = await ask(client, fake_openai, planner, "#2", "Up?")
    await quiet(app)
    request, notice = await pieces(app)
    assert (request["id"], request["state"], request["hold"]) == (
        asked["id"],
        "queued",
        "failed:model_unavailable",
    )
    assert (notice["reason"], notice["state"]) == ("failed:model_unavailable", "read")
    carried_on = next(b for b in bodies(fake_openai) if FAILED in last_user(b))
    assert "couldn't answer — its model was unavailable" in last_user(carried_on)
    assert await turn_rows(app, researcher) == []


async def test_a_failure_mid_answer_is_taken_back_and_the_asker_told(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    fake_openai.route(ASKED, ["half an ans"], disconnect_after=2)
    fake_openai.route(FAILED, ["Going on."])
    await ask(client, fake_openai, planner, "#2", "Flaky?")
    await quiet(app)
    request, notice = await pieces(app)
    assert (request["state"], request["hold"]) == ("queued", "failed:upstream_unreachable")
    assert (notice["reason"], notice["state"]) == ("failed:upstream_unreachable", "read")
    assert await turn_rows(app, researcher) == []
    assert (await detail(client, researcher))["draft"] is None


# --- the hop budget and the shared file changes -------------------------------------------


async def put_limits(client: httpx.AsyncClient, **values: int) -> None:
    response = await client.put("/api/admin/settings", json=values, headers=as_admin())
    assert response.status_code == 200, response.text


async def test_the_run_pauses_when_its_replies_are_used_up_and_allow_adds_as_many_again(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    await put_limits(client, hop_budget=1)
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = (await detail(client, planner))["project"]["id"]
    fake_openai.route(ASKED, ["Answered."])
    fake_openai.route(ANSWERED, ["Thanks."])
    await ask(client, fake_openai, planner, "#2", "One reply only?")
    await quiet(app)
    # Researcher's answer used the one reply; Planner's re-run waits.
    (chain,) = await chains(app)
    assert (chain["budget"], chain["used"], chain["paused"]) == (1, 1, "budget")
    reply = next(p for p in await pieces(app) if p["kind"] == "answer")
    assert reply["state"] == "queued"
    snapshot = (await client.get("/api/projects/activity", headers=ALICE)).json()
    (paused,) = snapshot["projects"][project_id]["paused"]
    assert (paused["chain"], paused["reason"], paused["first_words"]) == (
        chain["id"],
        "budget",
        "ask them",
    )
    # Leave paused hides the banner, on every device; it stays paused.
    hidden = await client.post(
        f"/api/projects/{project_id}/chains/{chain['id']}/hide", headers=ALICE
    )
    assert hidden.status_code == 200 and hidden.json()["hidden"] is True
    assert hidden.json()["reason"] == "budget"
    # Let them continue: as many more as the limit.
    allowed = await client.post(
        f"/api/projects/{project_id}/chains/{chain['id']}/allow", headers=ALICE
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json() | {"seconds": 0} == {
        "chain": chain["id"],
        "reason": None,
        "first_words": "ask them",
        "used": 1,
        "budget": 2,
        "changes": 0,
        "changes_allowed": 32,
        "seconds": 0,
        "hidden": False,
        "more": None,
    }
    await quiet(app)
    assert (await pieces(app))[-1]["state"] == "read"
    (chain,) = await chains(app)
    assert (chain["used"], chain["paused"]) == (2, None)
    again = await client.post(
        f"/api/projects/{project_id}/chains/{chain['id']}/allow", headers=ALICE
    )
    assert again.status_code == 409
    assert again.json()["detail"] == {"error": "not_paused", "paused": None}
    assert researcher


async def test_an_automatic_replys_proposals_spend_the_shared_changes_and_pause_the_run(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    await put_limits(client, max_file_changes=1)
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = (await detail(client, planner))["project"]["id"]
    write = call("write_file", {"path": "answer.txt", "content": "1999"}, call_id="w1")
    fake_openai.route(ASKED, [{"tool_calls": [write]}], finish_reason="tool_calls")
    fake_openai.route(ASKED, ["Wrote it down."])
    fake_openai.route(ANSWERED, ["Thanks."])
    await ask(client, fake_openai, planner, "#2", "Write it down?")
    await quiet(app)
    # It carries the question, so its write is a proposal, which takes a change as one would.
    (chain,) = await chains(app)
    assert (chain["changes"], chain["changes_allowed"], chain["paused"]) == (1, 1, "changes")
    assert next(p for p in await pieces(app) if p["kind"] == "answer")["state"] == "queued"
    assert await query(app, "SELECT COUNT(*) FROM project_file_versions") == [(0,)]
    allowed = await client.post(
        f"/api/projects/{project_id}/chains/{chain['id']}/allow", headers=ALICE
    )
    assert allowed.status_code == 200, allowed.text
    assert (allowed.json()["changes_allowed"], allowed.json()["reason"]) == (2, None)
    await quiet(app)
    (chain,) = await chains(app)
    assert (chain["used"], chain["paused"]) == (2, None)
    assert researcher


async def test_an_automatic_reply_may_change_only_what_its_run_has_left(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, _ = await garden(app, client, "Planner", "Researcher")
    project_id = (await detail(client, planner))["project"]["id"]
    await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    await ask(client, fake_openai, planner, "#2", "Ok?")
    # Two changes left of the run's 32: its next automatic reply may make two.
    await execute(app, "UPDATE mail_chains SET changes = 30")
    seen: list[int] = []
    real = turnrun.run_turn

    async def spied(plan: Any, generation: Any) -> None:
        if plan.automatic:
            seen.append(plan.changes_max)
        await real(plan, generation)

    monkeypatch.setattr(turnrun, "run_turn", spied)
    fake_openai.route(ASKED, ["Fine."])
    fake_openai.route(ANSWERED, ["Ok."])
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    await quiet(app)
    assert seen == [2, 2]


# --- a restart, Project Mode off ------------------------------------------------------------


async def test_after_a_restart_nothing_resumes_until_the_person_says_so(
    tmp_path: Path, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with app_with(tmp_path, fake_openai) as (app, client):
        planner, researcher = await garden(app, client, "Planner", "Researcher")
        project_id = (await detail(client, planner))["project"]["id"]
        asked = await ask(client, fake_openai, planner, "#2", "Across a restart?")
    async with automatic_app(tmp_path, fake_openai, monkeypatch) as (app, client):
        await asyncio.sleep(0.1)
        (chain,) = await chains(app)
        assert chain["paused"] == "restart"
        (request,) = await pieces(app)
        assert (request["id"], request["state"]) == (asked["id"], "queued")
        assert await turn_rows(app, researcher) == []
        snapshot = (await client.get("/api/projects/activity", headers=ALICE)).json()
        assert [p["reason"] for p in snapshot["projects"][project_id]["paused"]] == ["restart"]
        fake_openai.route(ASKED, ["Now."])
        fake_openai.route(ANSWERED, ["Good."])
        resumed = await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
        assert resumed.json()["resumed"] == [chain["id"]]
        await quiet(app)
        assert [p["state"] for p in await pieces(app)] == ["answered", "read"]


async def test_project_mode_off_stops_an_answer_mid_stream_and_pauses_what_waits(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = (await detail(client, planner))["project"]["id"]
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["A long", gate, " answer"])
    await ask(client, fake_openai, planner, "#2", "Long?")
    generation = await running_in(researcher)
    await wait_until(lambda: generation.turn_id is not None)
    off = await client.put("/api/admin/modes", json={"project": False}, headers=as_admin())
    assert off.status_code == 200
    await wait_until(lambda: generation.done)
    gate.set()
    assert generation.cancel_reason == "mode_off"
    assert generation.events[-1] == {
        "type": "cancelled",
        "outcome": "paused",
        "reason": "mode_off",
        "steps": 0,
    }
    (request,) = await pieces(app)
    assert (request["state"], request["hold"]) == ("queued", None)
    (chain,) = await chains(app)
    assert chain["paused"] == "mode_off"
    # Back on, nothing starts by itself; Resume does.
    on = await client.put("/api/admin/modes", json={"project": True}, headers=as_admin())
    assert on.status_code == 200
    await asyncio.sleep(0.1)
    assert (await pieces(app))[0]["state"] == "queued"
    fake_openai.route(ASKED, ["Done now."])
    fake_openai.route(ANSWERED, ["Thanks."])
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    await quiet(app)
    assert [p["state"] for p in await pieces(app)] == ["answered", "read"]


# --- one per project, the server's cap, in turn -----------------------------------------------


async def chat_in(
    client: httpx.AsyncClient, project_id: str, title: str, uid: str = "alice"
) -> str:
    body = {"endpoint_id": "ep-1", "model": "test-model", "project_id": project_id}
    response = await client.post(
        "/api/conversations", json={**body, "title": title}, headers=as_user(uid)
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def ask_as(
    client: httpx.AsyncClient, fake: RoutedFake, uid: str, asker: str, to: str, text: str
) -> None:
    step(fake, call("send_message", {"to": to, "text": text, "wants_reply": True}, call_id="q1"))
    answer(fake, "asked")
    response = await client.post(
        f"/api/conversations/{asker}/messages",
        json={"content": f"ask {to}"},
        headers=as_user(uid),
    )
    assert response.status_code == 201, response.text


def started_automatically(order: list[str]) -> Any:
    def seen(generation: Any) -> None:
        if generation.origin == "auto":
            order.append(generation.conversation_id)

    return hub.listen(on_start=seen)


async def test_one_automatic_reply_at_a_time_on_the_server_by_default(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    orchard = await new_project(client, name="Orchard")
    planner2, researcher2 = [await chat_in(client, orchard, t) for t in ("Planner", "Researcher")]
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Slow", gate, " one."])
    fake_openai.route(ASKED, ["Quick one."])
    for _ in range(2):
        fake_openai.route(ANSWERED, ["Thanks."])
    await ask(client, fake_openai, planner, "#2", "First?")
    await running_in(researcher)
    await ask_as(client, fake_openai, "alice", planner2, "#2", "Second?")
    await asyncio.sleep(0.1)
    assert hub.get(researcher2) is None
    assert (await detail(client, researcher2))["automatic"] == {"queued": True, "cause": "server"}
    snapshot = (await client.get("/api/projects/activity", headers=ALICE)).json()
    assert (snapshot["projects"][orchard]["queued"], snapshot["projects"][orchard]["cause"]) == (
        1,
        "server",
    )
    gate.set()
    await quiet(app)
    assert [p["state"] for p in await pieces(app)] == ["answered", "answered", "read", "read"]


async def test_one_automatic_reply_at_a_time_in_a_project_whatever_the_cap(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    await put_limits(client, auto_cap=4)
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Slow", gate, " one."])
    fake_openai.route(ASKED, ["Quick one."])
    fake_openai.route(ANSWERED, ["Both, thanks."])
    step(
        fake_openai,
        call("send_message", {"to": "#2", "text": "A?", "wants_reply": True}, call_id="m1"),
        call(
            "send_message", {"to": "#3", "text": "B?", "wants_reply": True}, index=1, call_id="m2"
        ),
    )
    answer(fake_openai, "asked both")
    assert (await send(client, planner, "ask both")).status_code == 201
    await running_in(researcher)
    await asyncio.sleep(0.1)
    assert hub.get(critic) is None
    assert (await detail(client, critic))["automatic"] == {"queued": True, "cause": "project"}
    gate.set()
    await quiet(app)
    assert [c["used"] for c in await chains(app)] == [3]


async def test_owners_take_turns_at_the_servers_one_slot(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    bobs = await new_project(client, uid="bob", name="Bob's")
    bob_planner, bob_researcher = [
        await chat_in(client, bobs, t, uid="bob") for t in ("Planner", "Researcher")
    ]
    order: list[str] = []
    unlisten = started_automatically(order)
    try:
        gate = asyncio.Event()
        fake_openai.route(ASKED, ["Alice's", gate, " answer."])
        fake_openai.route(ASKED, ["Bob's answer."])
        for _ in range(2):
            fake_openai.route(ANSWERED, ["Thanks."])
        await ask(client, fake_openai, planner, "#2", "Alice first?")
        await running_in(researcher)
        await ask_as(client, fake_openai, "bob", bob_planner, "#2", "Bob next?")
        gate.set()
        await quiet(app)
    finally:
        unlisten()
    # Alice's answer, then Bob's question before Alice's re-run, then hers.
    assert order == [researcher, bob_researcher, planner, bob_planner]


async def test_at_0_the_running_reply_finishes_and_the_person_moves_the_rest_on_by_hand(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    project_id = (await detail(client, planner))["project"]["id"]
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["1999", gate, "."])
    step(
        fake_openai,
        call("send_message", {"to": "#2", "text": "A?", "wants_reply": True}, call_id="m1"),
        call(
            "send_message", {"to": "#3", "text": "B?", "wants_reply": True}, index=1, call_id="m2"
        ),
    )
    answer(fake_openai, "asked both")
    assert (await send(client, planner, "ask both")).status_code == 201
    generation = await running_in(researcher)
    await wait_until(lambda: generation.turn_id is not None)
    assert (await detail(client, critic))["automatic"] == {"queued": True, "cause": "project"}
    await put_limits(client, auto_cap=0)
    # Behind the running reply, with nothing to start after it: held.
    await wait_until(lambda: app.state.scheduler.waiting.get(critic) == "held", timeout=1.0)
    assert (await detail(client, critic))["automatic"] == {"queued": True, "cause": "held"}
    # Setting 0 stopped nothing: the running reply finishes and lands.
    gate.set()
    await wait_until(lambda: generation.done)
    assert not generation.cancelled and generation.events[-1]["type"] == "done"
    await asyncio.sleep(0.1)
    assert not hub.generations()
    for chat in (planner, critic):
        assert (await detail(client, chat))["automatic"] == {"queued": True, "cause": "held"}
    snapshot = (await client.get("/api/projects/activity", headers=ALICE)).json()
    state = snapshot["projects"][project_id]
    assert (state["queued"], state["cause"], state["auto_paused"], state["paused"]) == (
        2,
        "held",
        None,
        [],
    )
    (chain,) = await chains(app)
    assert (chain["used"], chain["paused"]) == (1, None)  # the running reply's own charge
    # Answer by hand: it runs, and the answer goes back to the asker.
    second = next(p for p in await pieces(app) if p["recipient_id"] == critic)
    assert [p["id"] for p in (await detail(client, critic))["inbox"]] == [second["id"]]
    answer(fake_openai, "B, by hand.")
    assert (await send(client, critic, "", carry=[second["id"]])).status_code == 201
    by_hand = next(p for p in await pieces(app) if p["text"] == "B, by hand.")
    assert (by_hand["kind"], by_hand["recipient_id"], by_hand["state"], by_hand["hold"]) == (
        "answer",
        planner,
        "queued",
        None,
    )
    assert next(p for p in await pieces(app) if p["id"] == second["id"])["state"] == "answered"
    await asyncio.sleep(0.1)
    assert not hub.generations()  # the asker's re-run is held too
    # The person's next message in the asking chat carries both answers.
    shown = (await detail(client, planner))["waiting_mail"]
    assert [(p["kind"], p["text"]) for p in shown] == [
        ("answer", "1999."),
        ("answer", "B, by hand."),
    ]
    answer(fake_openai, "Both in, thanks.")
    assert (await send(client, planner, "go on")).status_code == 201
    carried = last_user(bodies(fake_openai)[-1])
    assert "1999." in carried and "B, by hand." in carried
    answers = [p for p in await pieces(app) if p["kind"] == "answer"]
    assert [(p["recipient_id"], p["state"]) for p in answers] == [
        (planner, "read"),
        (planner, "read"),
    ]
    await quiet(app)


async def test_at_0_a_stop_still_gives_up_and_its_notice_rides_the_persons_next_message(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Let me think", gate, " never sent"])
    asked = await ask(client, fake_openai, planner, "#2", "What year?")
    generation = await running_in(researcher)
    await wait_until(lambda: generation.turn_id is not None)
    await put_limits(client, auto_cap=0)
    assert (await stop(client, researcher)).status_code == 200
    gate.set()
    await wait_until(lambda: generation.done)
    await asyncio.sleep(0.1)
    assert generation.events[-1]["outcome"] == "gave_up"
    request, notice = await pieces(app)
    assert (request["id"], request["state"], request["hold"]) == (
        asked["id"],
        "queued",
        "failed:stopped",
    )
    assert (notice["kind"], notice["reason"], notice["state"]) == (
        "notice",
        "failed:stopped",
        "queued",
    )
    assert not hub.generations()
    shown = await detail(client, planner)
    assert shown["automatic"] == {"queued": True, "cause": "held"}
    assert [p["id"] for p in shown["waiting_mail"]] == [notice["id"]]
    answer(fake_openai, "Going on without it.")
    assert (await send(client, planner, "go on")).status_code == 201
    assert (await pieces(app))[1]["state"] == "read"
    assert "Researcher couldn't answer — the user stopped it" in last_user(
        bodies(fake_openai)[-1]
    )
    await quiet(app)


# --- Undo ------------------------------------------------------------------------------------


async def test_undo_of_an_automatic_answer_the_asker_has_tells_it_and_the_question_waits_again(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    write = call("write_file", {"path": "year.txt", "content": "1999"}, call_id="w1")
    fake_openai.route(ASKED, [{"tool_calls": [write]}], finish_reason="tool_calls")
    fake_openai.route(ASKED, ["It was 1999."])
    fake_openai.route(ANSWERED, ["Thanks."])
    asked = await ask(client, fake_openai, planner, "#2", "Which year?")
    await quiet(app)
    (chain,) = await chains(app)
    assert (chain["used"], chain["changes"]) == (2, 1)  # its write proposed
    undone = await client.post(f"/api/conversations/{researcher}/undo", json={}, headers=ALICE)
    assert undone.status_code == 200, undone.text
    assert not undone.json().get("files")
    assert undone.json()["draft"] is None
    found = await pieces(app)
    request = next(p for p in found if p["id"] == asked["id"])
    assert (request["state"], request["hold"]) == ("queued", "returned")
    answer_piece = next(p for p in found if p["kind"] == "answer")
    assert answer_piece["state"] == "read"  # the asker keeps it
    notice = next(p for p in found if p["kind"] == "notice")
    assert (notice["reason"], notice["recipient_id"], notice["state"]) == (
        "taken_back",
        planner,
        "queued",
    )
    assert await turn_rows(app, researcher) == []
    (chain,) = await chains(app)
    assert (chain["used"], chain["changes"]) == (1, 0)  # its reply refunded
    # Nothing restarts by itself: the question waits for the person.
    await quiet(app)
    assert await turn_rows(app, researcher) == []
    # Planner's next message carries the notice, labelled from the app.
    answer(fake_openai, "ok")
    assert (await send(client, planner, "and now?")).status_code == 201
    assert "the user took it back" in last_user(bodies(fake_openai)[-1])


async def test_undo_of_an_automatic_answer_still_queued_withdraws_it(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    await put_limits(client, hop_budget=1)
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    fake_openai.route(ASKED, ["1999."])
    asked = await ask(client, fake_openai, planner, "#2", "Year?")
    await quiet(app)  # Planner's re-run waits: the one reply is used
    undone = await client.post(f"/api/conversations/{researcher}/undo", json={}, headers=ALICE)
    assert undone.status_code == 200, undone.text
    request, reply = await pieces(app)
    assert (request["id"], request["state"], request["hold"]) == (asked["id"], "queued", "returned")
    assert (reply["kind"], reply["state"]) == ("answer", "withdrawn")
    (chain,) = await chains(app)
    assert (chain["used"], chain["paused"]) == (0, "budget")  # a refund lifts no pause


async def test_undo_of_the_asking_turn_stops_the_automatic_answer_being_written(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Writing", gate, " it"])
    asked = await ask(client, fake_openai, planner, "#2", "Year?")
    generation = await running_in(researcher)
    await wait_until(lambda: generation.turn_id is not None)
    undone = await client.post(f"/api/conversations/{planner}/undo", json={}, headers=ALICE)
    assert undone.status_code == 200, undone.text
    await wait_until(lambda: generation.done)
    gate.set()
    assert generation.cancel_reason == "request_withdrawn"
    (request,) = await pieces(app)
    assert (request["id"], request["state"]) == (asked["id"], "withdrawn")
    assert await turn_rows(app, researcher) == []


async def test_a_persons_answer_is_never_cancelled_by_the_askers_undo(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = (await detail(client, planner))["project"]["id"]
    await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    asked = await ask(client, fake_openai, planner, "#2", "Year?")
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["By hand", gate, " anyway."])
    by_hand = asyncio.create_task(send(client, researcher, "", carry=[asked["id"]]))
    await wait_until(lambda: (g := hub.get(researcher)) is not None and g.turn_id is not None)
    mine = hub.get(researcher)
    undone = await client.post(f"/api/conversations/{planner}/undo", json={}, headers=ALICE)
    assert undone.status_code == 200, undone.text
    assert not mine.cancelled
    gate.set()
    assert (await by_hand).status_code == 201
    (request,) = await pieces(app)
    assert request["state"] == "withdrawn"  # its landing skipped the withdrawn question
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)


# --- deletes ---------------------------------------------------------------------------------


async def test_deleting_the_asker_stops_the_answer_being_written_for_it(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Writing", gate, " it"])
    await ask(client, fake_openai, planner, "#2", "Year?")
    generation = await running_in(researcher)
    await wait_until(lambda: generation.turn_id is not None)
    deleted = await client.delete(f"/api/conversations/{planner}", headers=ALICE)
    assert deleted.status_code == 204
    await wait_until(lambda: generation.done)
    gate.set()
    assert generation.cancel_reason == "request_withdrawn"
    (request,) = await pieces(app)
    assert (request["state"], request["reason"]) == ("withdrawn", "sender_deleted")
    assert await turn_rows(app, researcher) == []


async def test_deleting_the_chat_answering_tells_the_asker(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Writing", gate, " it"])
    await ask(client, fake_openai, planner, "#2", "Year?")
    generation = await running_in(researcher)
    await wait_until(lambda: generation.turn_id is not None)
    deleted = await client.delete(f"/api/conversations/{researcher}", headers=ALICE)
    assert deleted.status_code == 204
    gate.set()
    assert generation.cancel_reason == "delete"
    request, notice = await pieces(app)
    assert (request["state"], request["reason"]) == ("withdrawn", "recipient_deleted")
    assert (notice["reason"], notice["recipient_id"], notice["state"]) == (
        "recipient_deleted",
        planner,
        "queued",
    )
    assert app.state.scheduler.closing == set()


async def test_deleting_a_project_mid_run_starts_nothing_after(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    project_id = (await detail(client, planner))["project"]["id"]
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Writing", gate, " it"])
    step(
        fake_openai,
        call("send_message", {"to": "#2", "text": "A?", "wants_reply": True}, call_id="m1"),
        call(
            "send_message", {"to": "#3", "text": "B?", "wants_reply": True}, index=1, call_id="m2"
        ),
    )
    answer(fake_openai, "asked both")
    assert (await send(client, planner, "ask both")).status_code == 201
    generation = await running_in(researcher)
    order: list[str] = []
    unlisten = started_automatically(order)
    try:
        deleted = await client.delete(f"/api/projects/{project_id}", headers=ALICE)
        assert deleted.status_code == 204
        gate.set()
        await asyncio.sleep(0.2)
    finally:
        unlisten()
    assert generation.done and order == []
    assert await pieces(app) == [] and critic
    assert app.state.scheduler.closing == set()


# --- the guarded claim --------------------------------------------------------------------------


async def started_nothing(app: FastAPI, researcher: str) -> None:
    await quiet(app)
    assert await turn_rows(app, researcher) == []
    assert [c["used"] for c in await chains(app)] == [0]


async def test_a_question_dismissed_before_the_turn_starts_is_left_alone(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    probe = ParkedProbe(monkeypatch, researcher)
    asked = await ask(client, fake_openai, planner, "#2", "Year?")
    await asyncio.wait_for(probe.entered.wait(), 5)
    dismissed = await client.post(f"/api/mail/{asked['id']}/dismiss", headers=ALICE)
    assert dismissed.status_code == 200
    probe.release.set()
    await started_nothing(app, researcher)
    request, notice = await pieces(app)
    assert request["state"] == "dismissed" and notice["reason"] == "dismissed"


@pytest.mark.parametrize("change", ["chain_paused", "project_stopped", "mode_off"])
async def test_what_changed_before_the_insert_aborts_the_turn_writing_nothing(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    probe = ParkedProbe(monkeypatch, researcher)
    asked = await ask(client, fake_openai, planner, "#2", "Year?")
    await asyncio.wait_for(probe.entered.wait(), 5)
    # Written straight into the store: the scheduler hears nothing of it.
    if change == "chain_paused":
        await execute(app, "UPDATE mail_chains SET paused = 'budget'")
    elif change == "project_stopped":
        await execute(app, "UPDATE projects SET auto_paused = 'stopped'")
    else:
        await execute(app, "UPDATE app_settings SET value = 'off' WHERE key = 'project_mode'")
    probe.release.set()
    await wait_until(lambda: not app.state.scheduler.running)
    assert await turn_rows(app, researcher) == []
    (request,) = await pieces(app)
    assert (request["id"], request["state"], request["hold"]) == (asked["id"], "queued", None)
    assert [c["used"] for c in await chains(app)] == [0]
    await execute(app, "UPDATE app_settings SET value = 'on' WHERE key = 'project_mode'")
    await execute(app, "UPDATE projects SET auto_paused = NULL")
    await execute(app, "UPDATE mail_chains SET paused = 'restart'")


async def test_an_undo_there_before_the_insert_sends_the_question_back_to_the_person(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    probe = ParkedProbe(monkeypatch, researcher)
    asked = await ask(client, fake_openai, planner, "#2", "Year?")
    await asyncio.wait_for(probe.entered.wait(), 5)
    hub.bump(researcher)  # what an Undo there does first
    probe.release.set()
    await started_nothing(app, researcher)
    (request,) = await pieces(app)
    assert (request["id"], request["state"], request["hold"]) == (asked["id"], "queued", "returned")


# --- files, a kept end, a re-run given up ---------------------------------------------------


def watch_automatic() -> tuple[list[Any], Any]:
    seen: list[Any] = []

    def started(generation: Any) -> None:
        if generation.origin == "auto":
            seen.append(generation)

    return seen, hub.listen(on_start=started)


async def test_an_automatic_kept_end_says_so_in_its_own_words(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    await put_limits(client, max_file_changes=1)
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    first = call("write_file", {"path": "a.md", "content": "a"}, call_id="w1")
    second = call("write_file", {"path": "b.md", "content": "b"}, call_id="w2")
    fake_openai.route(ASKED, [{"tool_calls": [first]}], finish_reason="tool_calls")
    fake_openai.route(ASKED, [{"tool_calls": [second]}], finish_reason="tool_calls")
    seen, unlisten = watch_automatic()
    try:
        await ask(client, fake_openai, planner, "#2", "Write two?")
        await quiet(app)
    finally:
        unlisten()
    # Its writes are proposals, each a change: past the run's one it ends kept.
    (answering,) = seen
    assert answering.conversation_id == researcher
    done = answering.events[-1]
    assert done["type"] == "done" and done["content"] == ""
    assert done["notices"] == [
        {
            "code": "changes_limit",
            "detail": (
                "This automatic reply stopped at its limit of 1 file change. The changes it"
                " proposed are kept for you to apply."
            ),
        }
    ]
    reply = next(p for p in await pieces(app) if p["kind"] == "answer")
    assert reply["text"] == (
        "(Researcher stopped at its limit on file changes without writing an answer; the"
        " changes it proposed are kept for the user to apply.)"
    )
    (chain,) = await chains(app)
    assert (chain["changes"], chain["paused"], chain["requests"]) == (1, "changes", 2)
    assert await query(app, "SELECT COUNT(*) FROM file_proposals") == [(1,)]


async def test_a_stopped_automatic_answer_whose_write_was_refused_has_nothing_to_take_back(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    write = call("write_file", {"path": "draft.md", "content": "half"}, call_id="w1")
    gate = asyncio.Event()
    fake_openai.route(ASKED, [{"tool_calls": [write]}], finish_reason="tool_calls")
    fake_openai.route(ASKED, ["Still", gate, " writing"])
    fake_openai.route(FAILED, ["On my own, then."])
    await ask(client, fake_openai, planner, "#2", "Draft it?")
    generation = await running_in(researcher)
    await wait_until(
        lambda: any(e.get("type") == "tool_result" for e in generation.events)
        and any(e.get("type") == "content" for e in generation.events)
    )
    stopped = await stop(client, researcher)
    assert stopped.status_code == 200
    gate.set()
    await quiet(app)
    terminal = generation.events[-1]
    assert (terminal["type"], terminal["outcome"], terminal["steps"]) == ("cancelled", "gave_up", 1)
    assert "files" not in terminal
    assert await turn_rows(app, researcher) == []
    (chain,) = await chains(app)
    assert chain["changes"] == 0


async def test_a_stop_of_a_rerun_for_a_waiting_question_gives_that_question_up(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    check = call("send_message", {"to": "#3", "text": "Check?", "wants_reply": True}, call_id="n1")
    fake_openai.route(
        "Answer Planner's request", [{"tool_calls": [check]}], finish_reason="tool_calls"
    )
    fake_openai.route("Answer Planner's request", ["Asked Critic."])
    fake_openai.route("Answer Researcher's request", ["Checked."])
    gate = asyncio.Event()
    fake_openai.route("with what has arrived above", ["Critic says", gate, " fine"])
    fake_openai.route(FAILED, ["Without it."])
    outer = await ask(client, fake_openai, planner, "#2", "Is it fine?")

    async def rerunning() -> bool:
        generation = hub.get(researcher)
        return (
            generation is not None
            and generation.origin == "auto"
            and (generation.holder or {}).get("kind") == "answering"
            # Dispatched by Critic's answer, not by the question itself.
            and (generation.holder or {}).get("dispatching") != outer["id"]
            and generation.turn_id is not None
            and any(e.get("type") == "content" for e in generation.events)
        )

    await wait_until(rerunning)
    stopped = await stop(client, researcher)
    assert stopped.status_code == 200
    gate.set()
    await quiet(app)
    found = {p["id"]: p for p in await pieces(app)}
    question = found[outer["id"]]
    # Taken up earlier, it stays in view where it was; held, and closed for Planner.
    assert (question["state"], question["hold"]) == ("read", "failed:stopped")
    notice = next(p for p in found.values() if p["reason"] == "failed:stopped")
    assert (notice["request_id"], notice["recipient_id"], notice["state"]) == (
        outer["id"],
        planner,
        "read",
    )
    reminder = next(p for p in found.values() if p["reason"] == "reminder")
    assert reminder["state"] == "withdrawn"  # never put back: the next turn makes another
    arrived = next(p for p in found.values() if p["kind"] == "answer")
    assert (arrived["state"], arrived["hold"]) == ("queued", "failed:stopped")
    waiting = (await detail(client, researcher))["answering"]
    assert [(w["request"]["id"], w["request"]["hold"]) for w in waiting] == [
        (outer["id"], "failed:stopped")
    ]
    # The person answers it by hand, with what arrived.
    answer(fake_openai, "Fine, by hand.")
    by_hand = await send(client, researcher, "", carry=[outer["id"]])
    assert by_hand.status_code == 201, by_hand.text
    fake_openai.route(ANSWERED, ["Late, but thanks."])
    await quiet(app)
    question = next(p for p in await pieces(app) if p["id"] == outer["id"])
    assert (question["state"], question["hold"]) == ("answered", None)
    assert critic


# --- what an automatic turn never touches or does ---------------------------------------------


async def save_draft(client: httpx.AsyncClient, chat: str, text: str) -> None:
    response = await client.put(
        f"/api/conversations/{chat}/draft", json={"draft": text}, headers=ALICE
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("end", ["lands", "stopped"])
async def test_an_automatic_turn_never_touches_the_draft_being_typed_there(
    automatic: App, fake_openai: RoutedFake, end: str
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    await save_draft(client, researcher, "half a thought")
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Answer", gate, " here."])
    fake_openai.route(ANSWERED if end == "lands" else FAILED, ["Ok."])
    await ask(client, fake_openai, planner, "#2", "Year?")
    generation = await running_in(researcher)
    await wait_until(lambda: generation.turn_id is not None)
    if end == "stopped":
        stopped = await stop(client, researcher)
        assert stopped.status_code == 200
    gate.set()
    await quiet(app)
    assert (await detail(client, researcher))["draft"] == "half a thought"


async def test_a_delivery_cancelled_never_cancels_its_turn(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = (await detail(client, planner))["project"]["id"]
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Still", gate, " answering."])
    fake_openai.route(ANSWERED, ["Ok."])
    await ask(client, fake_openai, planner, "#2", "Year?")
    generation = await running_in(researcher)
    delivery = app.state.scheduler.running[project_id]
    assert delivery.task is not None
    delivery.task.cancel()  # a loop tearing down, say
    await asyncio.wait({delivery.task})
    assert not generation.cancelled
    gate.set()
    await quiet(app)
    assert generation.events[-1]["type"] == "done"
    assert [p["state"] for p in await pieces(app)] == ["answered", "read"]


async def test_a_paused_runs_note_never_rides_an_automatic_turn(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, _, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    project_id = (await detail(client, planner))["project"]["id"]
    await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    # A note an automatic turn of a run now paused sent to Researcher.
    await pass_note(client, fake_openai, critic, "#2", "From the paused run.")
    await execute(
        app,
        "INSERT INTO mail_chains (id, project_id, owner_uid, first_words, created_at, paused)"
        " VALUES ('paused-run', ?, 'alice', 'earlier', 't', 'budget')",
        project_id,
    )
    await execute(app, "UPDATE mail SET chain_id = 'paused-run' WHERE kind = 'note'")
    await ask(client, fake_openai, planner, "#2", "Year?")
    fake_openai.route(ASKED, ["1999."])
    fake_openai.route(ANSWERED, ["Ok."])
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    await quiet(app)
    answering = next(b for b in bodies(fake_openai) if ASKED in last_user(b))
    assert "From the paused run." not in last_user(answering)
    note = next(p for p in await pieces(app) if p["kind"] == "note")
    assert note["state"] == "queued"  # it rides the person's next message there


async def test_no_automatic_turn_starts_with_no_file_changes_left(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = (await detail(client, planner))["project"]["id"]
    await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    await ask(client, fake_openai, planner, "#2", "Year?")
    await execute(app, "UPDATE mail_chains SET changes = changes_allowed")
    started: list[int] = []
    real = turnrun.run_turn

    async def spied(plan: Any, generation: Any) -> None:
        started.append(plan.changes_max)
        await real(plan, generation)

    monkeypatch.setattr(turnrun, "run_turn", spied)
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    await quiet(app)
    assert started == []
    (chain,) = await chains(app)
    assert chain["paused"] == "changes"
    assert await turn_rows(app, researcher) == []


async def test_a_held_answer_rides_only_the_persons_next_message(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, _, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    project_id = (await detail(client, planner))["project"]["id"]
    await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    step(
        fake_openai,
        call("send_message", {"to": "#2", "text": "A?", "wants_reply": True}, call_id="m1"),
        call(
            "send_message", {"to": "#3", "text": "B?", "wants_reply": True}, index=1, call_id="m2"
        ),
    )
    answer(fake_openai, "asked both")
    assert (await send(client, planner, "ask both")).status_code == 201
    second = next(p for p in await pieces(app) if p["recipient_id"] == critic)
    answer(fake_openai, "Critic's, by hand.")
    assert (await send(client, critic, "", carry=[second["id"]])).status_code == 201
    await execute(app, "UPDATE mail SET hold = 'failed:stopped' WHERE kind = 'answer'")
    fake_openai.route(ASKED, ["Researcher's."])
    fake_openai.route(ANSWERED, ["Thanks, Researcher."])
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    await quiet(app)
    rerun = last_user(next(b for b in bodies(fake_openai) if ANSWERED in last_user(b)))
    assert "Researcher's." in rerun and "Critic's, by hand." not in rerun
    held = next(p for p in await pieces(app) if p["text"] == "Critic's, by hand.")
    assert (held["state"], held["hold"]) == ("queued", "failed:stopped")


@pytest.mark.parametrize("what", ["chat", "project"])
async def test_a_delete_closes_to_the_scheduler_before_it_winds_down(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = (await detail(client, planner))["project"]["id"]
    closed: list[bool] = []
    real = hub.wind_down

    async def watched(conversation_id: str, **kwargs: Any) -> bool:
        closing = app.state.scheduler.closing
        closed.append(conversation_id in closing and (what == "chat" or project_id in closing))
        return await real(conversation_id, **kwargs)

    monkeypatch.setattr(hub, "wind_down", watched)
    url = f"/api/conversations/{researcher}" if what == "chat" else f"/api/projects/{project_id}"
    assert (await client.delete(url, headers=ALICE)).status_code == 204
    assert closed and all(closed)
    assert app.state.scheduler.closing == set()  # forgotten once done


# --- a nested question that closes without an answer --------------------------------------


async def test_a_nested_question_that_fails_still_lets_the_outer_one_be_answered(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, _ = await garden(app, client, "Planner", "Researcher")
    await small_chat(app, client, fake_openai, planner, "Critic")
    fake_openai.models.remove("small-model")  # Critic's model is down
    check = call("send_message", {"to": "#3", "text": "Check?", "wants_reply": True}, call_id="n1")
    fake_openai.route(
        "Answer Planner's request", [{"tool_calls": [check]}], finish_reason="tool_calls"
    )
    fake_openai.route("Answer Planner's request", ["Asked Critic."])
    fake_openai.route("with what has arrived above", ["Without Critic: yes."])
    fake_openai.route(ANSWERED, ["Good."])
    outer = await ask(client, fake_openai, planner, "#2", "Is it fine?")
    await quiet(app)
    found = {p["id"]: p for p in await pieces(app)}
    assert found[outer["id"]]["state"] == "answered"
    reply = next(p for p in found.values() if p["kind"] == "answer")
    assert (reply["text"], reply["state"], reply["recipient_id"]) == (
        "Without Critic: yes.",
        "read",
        planner,
    )
    notice = next(p for p in found.values() if p["reason"] == "failed:model_unavailable")
    assert notice["state"] == "read"  # Researcher's re-run saw it


async def test_a_nested_question_dismissed_still_lets_the_outer_one_be_answered(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    project_id = (await detail(client, planner))["project"]["id"]
    await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    outer = await ask(client, fake_openai, planner, "#2", "Is it fine?")
    # Researcher takes it up by hand, and asks Critic first.
    step(
        fake_openai,
        call("send_message", {"to": "#3", "text": "Check?", "wants_reply": True}, call_id="n1"),
    )
    answer(fake_openai, "Asked Critic.")
    taken_up = await send(client, researcher, "", carry=[outer["id"]])
    assert taken_up.status_code == 201, taken_up.text
    inner = next(p for p in await pieces(app) if p["recipient_id"] == critic)
    assert (await client.post(f"/api/mail/{inner['id']}/dismiss", headers=ALICE)).status_code == 200
    fake_openai.route("with what has arrived above", ["Without Critic: yes."])
    fake_openai.route(ANSWERED, ["Good."])
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    await quiet(app)
    found = {p["id"]: p for p in await pieces(app)}
    assert found[outer["id"]]["state"] == "answered"
    reply = next(p for p in found.values() if p["kind"] == "answer")
    assert (reply["text"], reply["state"]) == ("Without Critic: yes.", "read")


async def test_a_question_to_a_chat_whose_endpoint_was_removed(
    automatic: App, fake_openai: RoutedFake
) -> None:
    """M16: asking a chat whose endpoint was removed is refused like a
    disabled model; a question already waiting when it is removed fails as
    unavailable when it falls due, with no request in its name."""
    app, client = automatic
    (planner,) = await garden(app, client, "Planner")
    fake_openai.models.append("far-model")
    await seed_model(app, endpoint_id="ep-far", model="far-model", context_length=65536)
    rows = await query(app, "SELECT project_id FROM conversations WHERE id = ?", planner)
    project_id = rows[0][0]
    created = await client.post(
        "/api/conversations",
        json={
            "endpoint_id": "ep-far",
            "model": "far-model",
            "project_id": project_id,
            "title": "Far",
        },
        headers=ALICE,
    )
    assert created.status_code == 201, created.text
    far = created.json()["id"]
    stopped = await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    assert stopped.status_code == 200, stopped.text
    asked = await ask(client, fake_openai, planner, "#2", "Up?")
    removed = await client.delete(
        "/api/admin/endpoints/ep-far", headers=as_admin() | {"Content-Type": "application/json"}
    )
    assert removed.status_code == 204
    fake_openai.route(FAILED, ["Without Far, then."])
    resumed = await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    assert resumed.status_code == 200, resumed.text
    await quiet(app)
    request, notice = await pieces(app)
    assert (request["id"], request["hold"]) == (asked["id"], "failed:model_unavailable")
    assert notice["reason"] == "failed:model_unavailable"
    assert not any(b.get("model") == "far-model" for b in bodies(fake_openai))
    assert await turn_rows(app, far) == []

    response = await pass_note(
        client, fake_openai, planner, "#2", "Again?", content="ask again", wants_reply=True
    )
    tool = next(m for m in response.json()["step_messages"] if m["role"] == "tool")
    assert tool["sent"] is None
    assert tool["tool_summary"] == "Not sent: Far's model isn't available"
