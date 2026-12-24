"""How automatic replies end, through the real routes, the scheduler and
the fake upstream: a failed answer charged to its run of replies, so a run
whose answers keep failing still pauses at its budget (a person's Stop, and
their send pre-empting one, never charged); a rollback that fails said
``pending``, its end applied by the sweep or the Undo that takes the turn
back, a lone start row included, and never refunded; a re-run given up
holding only what it took; a Stop before the turn's first step and an
unnamed Stop; refusals that fail the question; Project Mode off pausing
what waits in another project; the send gate's automatic lane; the guarded
claim's own look at the epoch; one owner's projects taken in turn. Every
scenario ends on the invariant: no delivered piece is left that no turn
will land or take back."""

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
    RoutedFake,
    automatic_app,
    chains,
    pieces,
    quiet,
    running_in,
    turn_rows,
)
from conftest import as_admin
from fastapi import FastAPI
from mail_fixtures import assert_app_has_no_stranded_mail
from test_answering import ask
from test_automatic import (
    ask_as,
    chat_in,
    last_user,
    put_limits,
    started_automatically,
    stop,
    watch_automatic,
)
from test_files_upload import new_project
from test_messaging import detail, garden
from test_tool_loop import ALICE, answer, bodies, call, send, step, wait_until

from bungalow import mail, sendgate, turnrun, turns
from bungalow import scheduler as scheduler_module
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


def fail_rollback_once(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The next rollback that settles an automatic turn's mail raises (a
    revert that failed); later calls go through. → how many failed."""
    real = turns.return_turn
    failed: list[int] = []

    async def once(*args: Any, **kwargs: Any) -> Any:
        if not failed and kwargs.get("settle") is not None:
            failed.append(1)
            raise OSError("revert failed")
        return await real(*args, **kwargs)

    monkeypatch.setattr(turns, "return_turn", once)
    return failed


async def tick_soon(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scheduler_module, "SAFETY_TICK_S", 0.05)
    app.state.scheduler.wake()


def piece(found: list[dict[str, Any]], mail_id: str) -> dict[str, Any]:
    return next(p for p in found if p["id"] == mail_id)


# --- failures are charged -------------------------------------------------------------


async def test_answers_that_keep_failing_still_pause_their_run_at_its_budget(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    await put_limits(client, hop_budget=2)
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    again = call(
        "send_message", {"to": "#2", "text": "Try again?", "wants_reply": True}, call_id="a1"
    )
    for _ in range(4):
        fake_openai.route(ASKED, ["half an ans"], disconnect_after=2)
        fake_openai.route(FAILED, [{"tool_calls": [again]}], finish_reason="tool_calls")
        fake_openai.route(FAILED, ["asked again"])
    seen, unlisten = watch_automatic()
    try:
        await ask(client, fake_openai, planner, "#2", "Flaky?")
        await quiet(app)
    finally:
        unlisten()
    # Researcher's failed answer took one of the two replies, Planner asking
    # again the other: the third waits for the person.
    assert [g.conversation_id for g in seen] == [researcher, planner]
    (chain,) = await chains(app)
    assert (chain["used"], chain["budget"], chain["paused"]) == (2, 2, "budget")
    # Its one request counted, and no file changes.
    assert (chain["requests"], chain["changes"]) == (3, 0)
    held = [p for p in await pieces(app) if p["kind"] == "request"]
    assert [(p["state"], p["hold"]) for p in held] == [
        ("queued", "failed:upstream_unreachable"),
        ("queued", None),
    ]


async def test_a_send_pre_empting_a_started_automatic_turn_puts_the_question_back_uncharged(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    real = turnrun._admit
    parked: list[Any] = []

    async def parked_admit(generation: Any, *args: Any, **kwargs: Any) -> int:
        if generation.origin == "auto" and not parked:
            parked.append(generation)
            await asyncio.Event().wait()  # at the gate, before its start row
        return await real(generation, *args, **kwargs)

    monkeypatch.setattr(turnrun, "_admit", parked_admit)
    fake_openai.route("mine first", ["Yours first."])
    fake_openai.route(ASKED, ["Answered after."])
    fake_openai.route(ANSWERED, ["Thanks."])
    asked = await ask(client, fake_openai, planner, "#2", "When free?")
    await wait_until(lambda: bool(parked))
    generation = parked[0]
    assert hub.get(researcher) is generation and not generation.inserting
    mine = await send(client, researcher, "mine first")
    assert mine.status_code == 201, mine.text
    assert generation.cancel_reason == "preempted"
    assert generation.events[-1] == {
        "type": "cancelled",
        "outcome": "requeued",
        "reason": "preempted",
        "steps": 0,
    }
    await quiet(app)
    found = await pieces(app)
    assert not any(p["hold"] or (p["reason"] or "").startswith("failed:") for p in found)
    assert piece(found, asked["id"])["state"] == "answered"
    (chain,) = await chains(app)
    assert (chain["used"], chain["paused"]) == (2, None)  # the answer and the re-run only


# --- a rollback that fails -----------------------------------------------------------


async def test_a_stop_whose_rollback_fails_is_pending_then_given_up_by_the_sweep(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    write = call("write_file", {"path": "draft.md", "content": "half"}, call_id="w1")
    gate = asyncio.Event()
    fake_openai.route(ASKED, [{"tool_calls": [write]}], finish_reason="tool_calls")
    fake_openai.route(ASKED, ["Still", gate, " writing"])
    fake_openai.route(ASKED, ["Answered anyway."])  # a second run would say this
    fake_openai.route(FAILED, ["On my own, then."])
    asked = await ask(client, fake_openai, planner, "#2", "Draft it?")
    generation = await running_in(researcher)
    await wait_until(
        lambda: any(e.get("type") == "tool_result" for e in generation.events)
        and any(e.get("type") == "content" for e in generation.events)
    )
    failed = fail_rollback_once(monkeypatch)
    assert (await stop(client, researcher)).status_code == 200
    gate.set()
    await wait_until(lambda: generation.done)
    terminal = generation.events[-1]
    assert failed and (terminal["type"], terminal["outcome"], terminal["reason"]) == (
        "cancelled",
        "pending",
        "stop",
    )
    assert "files_pending" not in terminal  # its write was refused: no file to take back
    # Nothing told yet, and nothing answers it again meanwhile.
    await asyncio.sleep(0.1)
    assert piece(await pieces(app), asked["id"])["state"] == "delivered"
    await tick_soon(app, monkeypatch)

    async def given_up() -> bool:
        return piece(await pieces(app), asked["id"])["hold"] == "failed:stopped"

    await _until(given_up)
    await quiet(app)
    found = await pieces(app)
    assert (piece(found, asked["id"])["state"], piece(found, asked["id"])["hold"]) == (
        "queued",
        "failed:stopped",
    )
    notice = next(p for p in found if p["kind"] == "notice")
    assert (notice["reason"], notice["recipient_id"]) == ("failed:stopped", planner)
    assert not any(p["kind"] == "answer" for p in found)
    assert await turn_rows(app, researcher) == []
    assert len(_answering(fake_openai)) == 2  # its step and its answer, never a second run
    (chain,) = await chains(app)
    assert chain["used"] == 1  # Planner carrying on; the Stop charged nothing


async def test_a_no_tool_answer_whose_rollback_fails_is_taken_back_by_the_tick(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Let me think", gate, " never"])
    fake_openai.route(FAILED, ["Going on."])
    asked = await ask(client, fake_openai, planner, "#2", "What year?")
    generation = await running_in(researcher)
    await wait_until(lambda: generation.turn_id is not None)
    fail_rollback_once(monkeypatch)
    assert (await stop(client, researcher)).status_code == 200
    gate.set()
    await wait_until(lambda: generation.done)
    terminal = generation.events[-1]
    assert (terminal["outcome"], terminal["steps"]) == ("pending", 0)
    assert "files_pending" not in terminal
    assert [(r["role"], r["origin"]) for r in await turn_rows(app, researcher)] == [
        ("user", "auto")
    ]
    # The invariant sees a lone automatic start row no turn holds.
    with pytest.raises(AssertionError):
        await assert_app_has_no_stranded_mail(app)
    await tick_soon(app, monkeypatch)

    async def given_up() -> bool:
        return piece(await pieces(app), asked["id"])["hold"] == "failed:stopped"

    await _until(given_up)
    await quiet(app)
    assert await turn_rows(app, researcher) == []
    notice = next(p for p in await pieces(app) if p["kind"] == "notice")
    assert (notice["reason"], notice["state"]) == ("failed:stopped", "read")
    # The question waits for a hand answer, which goes through.
    fake_openai.route(ANSWERED, ["Late, thanks."])
    answer(fake_openai, "It was 1999.")
    by_hand = await send(client, researcher, "", carry=[asked["id"]])
    assert by_hand.status_code == 201, by_hand.text
    await quiet(app)


async def test_a_hand_answer_right_after_a_failed_rollback_takes_the_leftover_back_first(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Let me think", gate, " never"])
    fake_openai.route(FAILED, ["Going on."])
    fake_openai.route(ANSWERED, ["Late, thanks."])
    asked = await ask(client, fake_openai, planner, "#2", "What year?")
    generation = await running_in(researcher)
    await wait_until(lambda: generation.turn_id is not None)
    fail_rollback_once(monkeypatch)
    assert (await stop(client, researcher)).status_code == 200
    gate.set()
    await wait_until(lambda: generation.done)
    assert generation.events[-1]["outcome"] == "pending"
    # Before any tick: the send's own sweep takes the lone start row back,
    # with the give-up its Stop meant, and the hand answer goes through.
    answer(fake_openai, "It was 1999.")
    by_hand = await send(client, researcher, "", carry=[asked["id"]])
    assert by_hand.status_code == 201, by_hand.text
    await quiet(app)
    found = await pieces(app)
    assert piece(found, asked["id"])["state"] == "answered"
    notice = next(p for p in found if p["kind"] == "notice")
    assert notice["reason"] == "failed:stopped"


async def test_undo_of_an_answer_that_never_landed_refunds_nothing_and_gives_it_up(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = (await detail(client, planner))["project"]["id"]
    month = call("send_message", {"to": "#2", "text": "Month?", "wants_reply": True}, call_id="m1")
    write = call("write_file", {"path": "m.md", "content": "May"}, call_id="w1")
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["1999."])
    fake_openai.route(ANSWERED, [{"tool_calls": [month]}], finish_reason="tool_calls")
    fake_openai.route(ANSWERED, ["asked the month"])
    fake_openai.route(ASKED, [{"tool_calls": [write]}], finish_reason="tool_calls")
    fake_openai.route(ASKED, ["May", gate, " it is"])
    await ask(client, fake_openai, planner, "#2", "Year?")

    async def second_answer() -> bool:
        # The parked answer itself: under load the first answer's generation
        # (content "1999.") can still be registered, landing or done.
        generation = hub.get(researcher)
        return (
            generation is not None
            and generation.origin == "auto"
            and not generation.done
            and any(
                e.get("type") == "content" and "May" in e.get("text", "")
                for e in generation.events
            )
        )

    await _until(second_answer)
    generation = hub.get(researcher)
    assert generation is not None
    second = (generation.holder or {})["targets"][0]
    fail_rollback_once(monkeypatch)
    assert (await stop(client, researcher)).status_code == 200
    gate.set()
    await wait_until(lambda: generation.done)
    assert generation.events[-1]["outcome"] == "pending"
    assert "files_pending" not in generation.events[-1]  # its write was refused
    # Nothing runs meanwhile; the leftover is the chat's latest turn.
    await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    (chain,) = await chains(app)
    assert chain["used"] == 2
    undone = await client.post(f"/api/conversations/{researcher}/undo", json={}, headers=ALICE)
    assert undone.status_code == 200, undone.text
    assert not undone.json().get("files")
    (chain,) = await chains(app)
    assert chain["used"] == 2  # never charged, so never refunded
    found = await pieces(app)
    assert (piece(found, second)["state"], piece(found, second)["hold"]) == (
        "queued",
        "failed:stopped",
    )
    notice = next(p for p in found if p["kind"] == "notice")
    assert (notice["reason"], notice["request_id"]) == ("failed:stopped", second)
    assert turns.pending_end(generation.turn_id or "") is None
    fake_openai.route(FAILED, ["Without the month."])
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    await quiet(app)


# --- giving up holds only what the turn took --------------------------------------------


async def test_giving_up_a_rerun_leaves_an_answer_that_arrived_since_to_start_the_next(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, critic = await garden(app, client, "Planner", "Critic")
    first, second = asyncio.Event(), asyncio.Event()
    fake_openai.route(ASKED, ["Thinking", first, " never"])
    fake_openai.route(FAILED, ["Going on", second, " without it"])
    fake_openai.route(ANSWERED, ["Thanks for the hand answer."])
    asked = await ask(client, fake_openai, planner, "#2", "Fine?")
    await running_in(critic)

    async def critic_asked() -> bool:
        return any(ASKED in last_user(b) for b in bodies(fake_openai))

    await _until(critic_asked)
    assert (await stop(client, critic)).status_code == 200
    first.set()

    async def carrying_on() -> bool:
        generation = hub.get(planner)
        return (
            generation is not None
            and generation.origin == "auto"
            and any(e.get("type") == "content" for e in generation.events)
        )

    await _until(carrying_on)
    # The person answers Critic's question by hand while Planner carries on.
    answer(fake_openai, "Fine, by hand.")
    by_hand = await send(client, critic, "", carry=[asked["id"]])
    assert by_hand.status_code == 201, by_hand.text
    late = next(p for p in await pieces(app) if p["kind"] == "answer")
    assert (late["state"], late["hold"]) == ("queued", None)
    assert (await stop(client, planner)).status_code == 200
    second.set()
    await quiet(app)
    found = await pieces(app)
    assert (piece(found, late["id"])["state"], piece(found, late["id"])["hold"]) == ("read", None)
    notice = next(p for p in found if p["kind"] == "notice")
    assert notice["hold"] == "failed:stopped"  # what the stopped re-run took
    assert any("Fine, by hand." in last_user(b) for b in bodies(fake_openai))


# --- Stops ---------------------------------------------------------------------------------


async def test_a_stop_before_the_turns_first_step_gives_up_the_question(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, _ = await garden(app, client, "Planner", "Researcher")
    real = hub.start
    reaped: list[Any] = []

    def stopping(conversation_id: str, factory: Any, **kwargs: Any) -> Any:
        generation = real(conversation_id, factory, **kwargs)
        if kwargs.get("origin") == "auto" and not reaped:
            reaped.append(generation)
            hub.cancel(conversation_id, reason="stop", generation_id=generation.id)
        return generation

    monkeypatch.setattr(hub, "start", stopping)
    fake_openai.route(FAILED, ["Going on without it."])
    asked = await ask(client, fake_openai, planner, "#2", "Anything?")
    await wait_until(lambda: bool(reaped) and reaped[0].done)
    await quiet(app)
    assert reaped[0].events[-1] == {
        "type": "cancelled",
        "outcome": "gave_up",
        "reason": "stop",
        "steps": 0,
    }
    found = await pieces(app)
    assert (piece(found, asked["id"])["state"], piece(found, asked["id"])["hold"]) == (
        "queued",
        "failed:stopped",
    )
    notice = next(p for p in found if p["kind"] == "notice")
    assert (notice["reason"], notice["state"]) == ("failed:stopped", "read")


async def test_an_unnamed_stop_never_reaches_an_automatic_reply(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Working", gate, " on it."])
    fake_openai.route(ANSWERED, ["Thanks."])
    asked = await ask(client, fake_openai, planner, "#2", "Year?")
    generation = await running_in(researcher)
    # A Stop from a page that last saw its own reply running names nothing.
    refused = await client.post(
        f"/api/conversations/{researcher}/cancel", json={}, headers=ALICE
    )
    assert refused.status_code == 409
    assert refused.json()["detail"] == {
        "error": "stale",
        "generation_id": generation.id,
        "for": {"id": planner, "number": 1, "title": "Planner", "kind": "answering"},
    }
    assert not generation.cancelled
    gate.set()
    await quiet(app)
    found = await pieces(app)
    assert (piece(found, asked["id"])["state"], piece(found, asked["id"])["hold"]) == (
        "answered",
        None,
    )


# --- refusals that fail the question ----------------------------------------------------


@pytest.mark.parametrize(
    ("refusal", "code"),
    [("context_overflow", "out_of_room"), ("images_over_budget", "images_over_budget")],
)
async def test_a_refusal_the_chat_cannot_get_past_fails_the_question_once(
    automatic: App,
    fake_openai: RoutedFake,
    monkeypatch: pytest.MonkeyPatch,
    refusal: str,
    code: str,
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    real = turnrun.plan_turn
    tried: list[str] = []

    async def refusing(app_: Any, db: Any, conversation: Any, *args: Any, **kwargs: Any) -> Any:
        if conversation["id"] == researcher and kwargs.get("dispatch") is not None:
            tried.append(conversation["id"])
            raise turnrun.Refusal(refusal, 422, {"error": refusal})
        return await real(app_, db, conversation, *args, **kwargs)

    monkeypatch.setattr(turnrun, "plan_turn", refusing)
    fake_openai.route(FAILED, ["Without it."])
    asked = await ask(client, fake_openai, planner, "#2", "Everything?")
    await quiet(app)
    await asyncio.sleep(0.2)  # several of the fixture's retry intervals
    assert tried == [researcher]
    found = await pieces(app)
    assert (piece(found, asked["id"])["state"], piece(found, asked["id"])["hold"]) == (
        "queued",
        f"failed:{code}",
    )
    notice = next(p for p in found if p["kind"] == "notice")
    assert (notice["reason"], notice["recipient_id"], notice["state"]) == (
        f"failed:{code}",
        planner,
        "read",
    )


# --- Project Mode off, the gate, the claim, the rotation --------------------------------


async def test_project_mode_off_pauses_what_waits_in_another_project_and_on_starts_nothing(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    orchard = await new_project(client, name="Orchard")
    asker, helper = [await chat_in(client, orchard, t) for t in ("Asker", "Helper")]
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Slow", gate, " one."])
    await ask(client, fake_openai, planner, "#2", "First?")
    await running_in(researcher)
    await ask_as(client, fake_openai, "alice", asker, "#2", "Second?")
    await asyncio.sleep(0.1)
    assert (await detail(client, helper))["automatic"] == {"queued": True, "cause": "server"}
    admin = as_admin()
    off = await client.put("/api/admin/modes", json={"project": False}, headers=admin)
    assert off.status_code == 200
    await wait_until(lambda: hub.get(researcher) is None)
    gate.set()
    on = await client.put("/api/admin/modes", json={"project": True}, headers=admin)
    assert on.status_code == 200
    await asyncio.sleep(0.2)
    await quiet(app)
    assert await turn_rows(app, helper) == []
    paused = {c["first_words"]: c["paused"] for c in await chains(app)}
    assert set(paused.values()) == {"mode_off"} and len(paused) == 2
    fake_openai.route(ASKED, ["Now."])
    fake_openai.route(ANSWERED, ["Thanks."])
    resumed = await client.post(f"/api/projects/{orchard}/automatic/resume", headers=ALICE)
    assert resumed.status_code == 200
    await quiet(app)
    assert [r["role"] for r in await turn_rows(app, helper)] == ["user", "assistant"]
    project_id = (await detail(client, planner))["project"]["id"]
    fake_openai.route(ASKED, ["Again."])
    fake_openai.route(ANSWERED, ["Ok."])
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    await quiet(app)


async def test_every_request_of_an_automatic_turn_takes_the_gates_automatic_lane(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    monkeypatch.setattr(sendgate, "weight_of", lambda image_bytes: 1)
    real = sendgate.gate.acquire
    taken: list[tuple[str | None, bool]] = []

    async def watched(weight: int, *, automatic: bool = False) -> None:
        task = asyncio.current_task()
        owner = next((g for g in hub.generations() if g._task is task), None)
        taken.append((owner.conversation_id if owner is not None else None, automatic))
        await real(weight, automatic=automatic)

    monkeypatch.setattr(sendgate.gate, "acquire", watched)
    listing = call("list_chats", {}, call_id="l1")
    fake_openai.route(ASKED, [{"tool_calls": [listing]}], finish_reason="tool_calls")
    fake_openai.route(ASKED, ["Two of us."])
    fake_openai.route(ANSWERED, ["Thanks."])
    await ask(client, fake_openai, planner, "#2", "Who is here?")
    await quiet(app)
    automatic_lane = [flag for chat, flag in taken if chat == researcher]
    assert automatic_lane == [True, True]  # its step and its answer
    persons = [flag for chat, flag in taken[:2]]
    assert [chat for chat, _ in taken[:2]] == [planner, planner]
    assert persons == [False, False]  # the person's own send, and its step


async def test_an_epoch_moved_inside_the_claim_aborts_the_turn_and_returns_the_question(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    real = mail.claim_dispatching
    bumped: list[str] = []

    async def undone_meanwhile(conn: Any, conversation_id: str, *args: Any, **kwargs: Any) -> Any:
        if not bumped:
            bumped.append(conversation_id)
            hub.bump(conversation_id)  # an Undo there after the turn's early look
        return await real(conn, conversation_id, *args, **kwargs)

    monkeypatch.setattr(mail, "claim_dispatching", undone_meanwhile)
    seen, unlisten = watch_automatic()
    try:
        asked = await ask(client, fake_openai, planner, "#2", "Year?")
        await wait_until(lambda: bool(seen) and seen[0].done)
        await quiet(app)
    finally:
        unlisten()
    assert bumped == [researcher]
    assert seen[0].events[-1]["outcome"] == "aborted"
    assert await turn_rows(app, researcher) == []
    (request,) = await pieces(app)
    assert (request["id"], request["state"], request["hold"]) == (asked["id"], "queued", "returned")
    assert [c["used"] for c in await chains(app)] == [0]


async def test_one_owners_projects_take_turns_at_the_servers_one_slot(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    garden_id = (await detail(client, planner))["project"]["id"]
    orchard = await new_project(client, name="Orchard")
    asker, helper = [await chat_in(client, orchard, t) for t in ("Asker", "Helper")]
    for project_id in (garden_id, orchard):
        await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    # Two questions wait in the garden, older than the orchard's one.
    step(
        fake_openai,
        call("send_message", {"to": "#2", "text": "A?", "wants_reply": True}, call_id="m1"),
        call(
            "send_message", {"to": "#3", "text": "B?", "wants_reply": True}, index=1, call_id="m2"
        ),
    )
    answer(fake_openai, "asked both")
    assert (await send(client, planner, "ask both")).status_code == 201
    await ask_as(client, fake_openai, "alice", asker, "#2", "C?")
    gate = asyncio.Event()
    fake_openai.route("Answer Planner's request", ["Slow", gate, "."])
    fake_openai.route("Answer Planner's request", ["Quick."])
    fake_openai.route("Answer Asker's request", ["The orchard's."])
    for _ in range(2):
        fake_openai.route(ANSWERED, ["Thanks."])
    order: list[str] = []
    unlisten = started_automatically(order)
    try:
        await client.post(f"/api/projects/{garden_id}/automatic/resume", headers=ALICE)
        await running_in(researcher)
        await client.post(f"/api/projects/{orchard}/automatic/resume", headers=ALICE)
        await asyncio.sleep(0.05)
        gate.set()
        await quiet(app)
    finally:
        unlisten()
    # The garden served, then the orchard — not the garden's older second.
    assert order[:2] == [researcher, helper]
    assert critic in order


# --- helpers --------------------------------------------------------------------------------


async def _until(check: Any, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not await check():
        if loop.time() > deadline:
            raise AssertionError("condition never held")
        await asyncio.sleep(0.02)


def _answering(fake: RoutedFake) -> list[Any]:
    return [b for b in bodies(fake) if ASKED in last_user(b)]
