"""The scheduler's rules, through the real routes and the fake upstream: no
automatic turn while a person's reply on the same endpoint waits for its
first event, nor into a chat whose person's send registered while the
scheduler read; the idle bound on automatic requests only; the admin's two
limits, their bounds and defaults, and the wake a PUT gives; the cap at 0
holding everything (``held``), a delivery already in its pre-flight or
a pass that read the old cap included, until a raise starts it; a closed
project or chat never dispatched into; the tick's sweep of stranded mail;
the automatic reply controls' refusals; and what the activity feed says of
an automatic turn."""

import asyncio
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from automatic_fixtures import (
    ANSWERED,
    ASKED,
    ParkedProbe,
    RoutedFake,
    automatic_app,
    chains,
    pieces,
    quiet,
    running_in,
    turn_rows,
)
from conftest import as_admin, as_user
from fastapi import FastAPI
from feed_fixtures import open_feed
from mail_fixtures import app_db
from test_answering import ask
from test_files_upload import execute
from test_messaging import detail, garden, small_chat
from test_project_attach import JSON
from test_tool_loop import ALICE, answer, call, send, step, wait_until

from bungalow import mail, turnrun, upstream
from bungalow import scheduler as scheduler_module
from bungalow.config import load_settings
from bungalow.streamhub import hub

App = tuple[FastAPI, httpx.AsyncClient]
BOB = as_user("bob") | JSON


@pytest.fixture
def fake_openai() -> RoutedFake:
    return RoutedFake(models=["test-model"])


@pytest.fixture
async def automatic(
    tmp_path: Path, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[App]:
    async with automatic_app(tmp_path, fake_openai, monkeypatch) as running:
        yield running


async def project_of(client: httpx.AsyncClient, chat: str) -> str:
    return str((await detail(client, chat))["project"]["id"])


def dispatches(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The chats an automatic delivery takes the pre-flight of, as it is
    dispatched (the check before ``hub.start`` is only the belt)."""
    seen: list[str] = []
    real = hub.begin_preflight

    def watched(conversation_id: str, *, automatic: bool = False, **kwargs: Any) -> Any:
        if automatic:
            seen.append(conversation_id)
        return real(conversation_id, automatic=automatic, **kwargs)

    monkeypatch.setattr(hub, "begin_preflight", watched)
    return seen


async def test_nothing_starts_while_a_persons_reply_on_the_endpoint_waits_for_its_first_event(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    prefilling, streaming, answering = asyncio.Event(), asyncio.Event(), asyncio.Event()
    fake_openai.route("mine, slowly", ["Here", streaming, "."], hold=prefilling)
    fake_openai.route(ASKED, ["Answer", answering, "ed."])
    fake_openai.route(ANSWERED, ["Thanks."])
    slow = asyncio.create_task(send(client, critic, "mine, slowly"))
    await wait_until(lambda: hub.get(critic) is not None)
    await ask(client, fake_openai, planner, "#2", "Year?")
    await asyncio.sleep(0.1)
    assert hub.get(researcher) is None  # the engine is prefilling a person's reply
    # Its response open (the first event), automatic work goes on meanwhile.
    prefilling.set()
    await running_in(researcher, timeout=2.0)
    assert not hub.get(critic).done
    streaming.set()
    answering.set()
    assert (await slow).status_code == 201
    await quiet(app)
    assert [p["state"] for p in await pieces(app)] == ["answered", "read"]


async def test_a_persons_send_that_registered_while_the_scheduler_read_goes_first(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = await project_of(client, planner)
    await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    await ask(client, fake_openai, planner, "#2", "Year?")
    real = mail.ready
    registered: list[Any] = []

    async def racing(conn: Any) -> list[mail.Ready]:
        found = await real(conn)
        # A person's send takes the chat's pre-flight while the pass reads.
        if not registered:
            registered.append(hub.begin_user_preflight(researcher))
        return found

    monkeypatch.setattr(mail, "ready", racing)
    dispatched = dispatches(monkeypatch)
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    await wait_until(lambda: bool(registered))
    await asyncio.sleep(0.1)
    assert hub.get(researcher) is None
    assert dispatched == []  # skipped at dispatch, not only before hub.start
    hub.end_preflight(researcher, registered[0])
    monkeypatch.setattr(mail, "ready", real)
    fake_openai.route(ASKED, ["Now."])
    fake_openai.route(ANSWERED, ["Ok."])
    app.state.scheduler.wake()
    await quiet(app)
    assert [p["state"] for p in await pieces(app)] == ["answered", "read"]


async def test_only_automatic_requests_get_the_idle_bound(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, _ = await garden(app, client, "Planner", "Researcher")
    bounds: list[Any] = []
    real = upstream.chat_completion_stream

    def spied(*args: Any, **kwargs: Any) -> Any:
        bounds.append(kwargs.get("idle_timeout_s"))
        return real(*args, **kwargs)

    monkeypatch.setattr(upstream, "chat_completion_stream", spied)
    fake_openai.route(ASKED, ["Answered."])
    fake_openai.route(ANSWERED, ["Thanks."])
    await ask(client, fake_openai, planner, "#2", "Year?")
    await quiet(app)
    # The person's two requests (a step, the answer), then the two automatic turns'.
    assert bounds == [None, None, upstream.AUTO_IDLE_TIMEOUT_S, upstream.AUTO_IDLE_TIMEOUT_S]


async def test_the_two_limits_are_admin_settings_and_a_put_wakes_the_scheduler(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic

    async def put(values: dict[str, Any]) -> httpx.Response:
        return await client.put("/api/admin/settings", json=values, headers=as_admin())

    report = (await client.get("/api/admin/settings", headers=as_admin())).json()
    assert report["limits"]["hop_budget"] == {
        "value": 10, "saved": None, "default": 10, "floor": 1, "ceiling": 100,
        "source": "env", "clamped": False,
    }
    assert report["limits"]["auto_cap"] == {
        "value": 1, "saved": None, "default": 1, "floor": 0, "ceiling": 8,
        "source": "env", "clamped": False,
    }
    for bad in ({"hop_budget": 0}, {"hop_budget": 101}, {"auto_cap": -1}, {"auto_cap": 9}):
        assert (await put(bad)).status_code == 422, bad
    assert load_settings({"BUNGALOW_HOP_BUDGET": "4", "BUNGALOW_AUTO_CAP": "2"}).hop_budget == 4
    assert load_settings({"BUNGALOW_AUTO_CAP": "2"}).auto_cap == 2
    assert load_settings({"BUNGALOW_AUTO_CAP": "0"}).auto_cap == 0
    assert load_settings({"BUNGALOW_HOP_BUDGET": "", "BUNGALOW_AUTO_CAP": ""}).auto_cap == 1
    # Two projects, one running, the other held by the cap; raising it starts
    # the other at once, well before the tick.
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    orchard = (
        await client.post("/api/projects", json={"name": "Orchard"}, headers=ALICE)
    ).json()["id"]
    body = {"endpoint_id": "ep-1", "model": "test-model", "project_id": orchard}
    planner2 = (
        await client.post("/api/conversations", json={**body, "title": "Planner"}, headers=ALICE)
    ).json()["id"]
    researcher2 = (
        await client.post(
            "/api/conversations", json={**body, "title": "Researcher"}, headers=ALICE
        )
    ).json()["id"]
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Slow", gate, " one."])
    fake_openai.route(ASKED, ["Second.", gate, " two"])
    for _ in range(2):
        fake_openai.route(ANSWERED, ["Thanks."])
    await ask(client, fake_openai, planner, "#2", "One?")
    await running_in(researcher)
    await ask(client, fake_openai, planner2, "#2", "Two?")
    await asyncio.sleep(0.05)
    assert hub.get(researcher2) is None
    assert (await put({"auto_cap": 2})).status_code == 200
    await running_in(researcher2, timeout=1.0)
    gate.set()
    await quiet(app)
    assert (await put({"hop_budget": 3})).json()["limits"]["hop_budget"]["value"] == 3


async def test_at_0_nothing_starts_what_waits_is_held_and_a_raise_alone_starts_it(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = await project_of(client, planner)
    held = await client.put("/api/admin/settings", json={"auto_cap": 0}, headers=as_admin())
    assert held.status_code == 200, held.text
    assert held.json()["limits"]["auto_cap"]["value"] == 0
    dispatched = dispatches(monkeypatch)
    async with open_feed(app) as feed:
        assert (await feed.event())["type"] == "snapshot"
        await ask(client, fake_openai, planner, "#2", "Year?")
        assert await feed.until("queue", project=project_id) == {
            "type": "queue",
            "project": project_id,
            "queued": 1,
            "cause": "held",
        }
    # The project's own Stop and Resume never lift the server's hold.
    await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    await asyncio.sleep(0.1)  # every wake so far (the landing, the grace, Resume) has passed
    assert dispatched == [] and hub.get(researcher) is None
    assert (await detail(client, researcher))["automatic"] == {"queued": True, "cause": "held"}
    snapshot = (await client.get("/api/projects/activity", headers=ALICE)).json()
    state = snapshot["projects"][project_id]
    assert (state["queued"], state["cause"], state["auto_paused"], state["paused"]) == (
        1,
        "held",
        None,
        [],
    )
    (chain,) = await chains(app)
    assert (chain["used"], chain["paused"]) == (0, None)
    (request,) = await pieces(app)
    assert (request["state"], request["hold"]) == ("queued", None)
    # Raised: the PUT's own wake starts it, long before the tick.
    fake_openai.route(ASKED, ["1999."])
    fake_openai.route(ANSWERED, ["Thanks."])
    raised = await client.put("/api/admin/settings", json={"auto_cap": 1}, headers=as_admin())
    assert raised.status_code == 200
    await wait_until(lambda: researcher in dispatched, timeout=1.0)
    await quiet(app)
    assert [p["state"] for p in await pieces(app)] == ["answered", "read"]


def automatic_starts() -> tuple[list[str], Any]:
    seen: list[str] = []

    def started(generation: Any) -> None:
        if generation.origin == "auto":
            seen.append(generation.conversation_id)

    return seen, hub.listen(on_start=started)


async def test_0_set_during_a_deliverys_preflight_holds_it_uncharged(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    probe = ParkedProbe(monkeypatch, researcher)
    started, unlisten = automatic_starts()
    try:
        await ask(client, fake_openai, planner, "#2", "Year?")
        await asyncio.wait_for(probe.entered.wait(), 5)
        held = await client.put("/api/admin/settings", json={"auto_cap": 0}, headers=as_admin())
        assert held.status_code == 200, held.text
        probe.release.set()
        await wait_until(lambda: app.state.scheduler.waiting.get(researcher) == "held")
        assert started == [] and hub.get(researcher) is None
        assert (await detail(client, researcher))["automatic"] == {"queued": True, "cause": "held"}
        (chain,) = await chains(app)
        assert (chain["used"], chain["paused"]) == (0, None)
        (request,) = await pieces(app)
        assert (request["state"], request["hold"]) == ("queued", None)
        fake_openai.route(ASKED, ["1999."])
        fake_openai.route(ANSWERED, ["Thanks."])
        await client.put("/api/admin/settings", json={"auto_cap": 1}, headers=as_admin())
        await quiet(app)
        assert started == [researcher, planner]
    finally:
        unlisten()


async def test_0_saved_while_a_pass_reads_the_old_cap_dispatches_nothing(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    entered, release = asyncio.Event(), asyncio.Event()
    real = scheduler_module.limits.in_force

    async def parked(conn: Any, settings: Any) -> dict[str, int]:
        caps = await real(conn, settings)
        if asyncio.current_task() is app.state.scheduler._task and not entered.is_set():
            entered.set()
            await release.wait()
        return caps

    monkeypatch.setattr(scheduler_module.limits, "in_force", parked)
    dispatched = dispatches(monkeypatch)
    await ask(client, fake_openai, planner, "#2", "Year?")
    await asyncio.wait_for(entered.wait(), 5)
    held = await client.put("/api/admin/settings", json={"auto_cap": 0}, headers=as_admin())
    assert held.status_code == 200, held.text
    release.set()  # the pass goes on with the 1 it read before the PUT
    await wait_until(lambda: app.state.scheduler.waiting.get(researcher) == "held")
    assert dispatched == []
    fake_openai.route(ASKED, ["1999."])
    fake_openai.route(ANSWERED, ["Thanks."])
    await client.put("/api/admin/settings", json={"auto_cap": 1}, headers=as_admin())
    await quiet(app)
    assert [p["state"] for p in await pieces(app)] == ["answered", "read"]


async def test_a_run_started_after_the_limit_changed_gets_the_new_budget(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    await client.put("/api/admin/settings", json={"hop_budget": 5}, headers=as_admin())
    planner, _ = await garden(app, client, "Planner", "Researcher")
    fake_openai.route(ASKED, ["Yes."])
    fake_openai.route(ANSWERED, ["Ok."])
    await ask(client, fake_openai, planner, "#2", "Five?")
    await quiet(app)
    (chain,) = await chains(app)
    assert (chain["budget"], chain["used"]) == (5, 2)


async def test_nothing_is_dispatched_into_a_project_being_deleted(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = await project_of(client, planner)
    app.state.scheduler.close(project_id)
    dispatched = dispatches(monkeypatch)
    try:
        await ask(client, fake_openai, planner, "#2", "Year?")
        app.state.scheduler.wake()
        await asyncio.sleep(0.1)
        assert hub.get(researcher) is None and dispatched == []
    finally:
        fake_openai.route(ASKED, ["Now."])
        fake_openai.route(ANSWERED, ["Ok."])
        app.state.scheduler.forget(project_id)
    await quiet(app)
    assert [p["state"] for p in await pieces(app)] == ["answered", "read"]


async def test_the_tick_sweeps_a_chat_holding_delivered_mail_no_turn_will_land(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = await project_of(client, planner)
    await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    asked = await ask(client, fake_openai, planner, "#2", "Year?")
    # A rollback that failed: delivered mail whose link was cleared.
    await execute(app, "UPDATE mail SET state = 'delivered' WHERE id = ?", asked["id"])
    monkeypatch.setattr(scheduler_module, "SAFETY_TICK_S", 0.05)
    app.state.scheduler.wake()  # the loop picks up the shorter tick after this pass

    async def swept() -> bool:
        conn = await app_db(app)
        try:
            return not await mail.stranded(conn)
        finally:
            await conn.close()

    await wait_until(swept)
    (request,) = await pieces(app)
    assert (request["state"], request["hold"]) == ("queued", "returned")
    assert await turn_rows(app, researcher) == []


async def test_the_controls_refuse_another_users_run_and_one_not_paused(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, _ = await garden(app, client, "Planner", "Researcher")
    project_id = await project_of(client, planner)
    await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    await ask(client, fake_openai, planner, "#2", "Year?")
    (chain,) = await chains(app)
    base = f"/api/projects/{project_id}/chains/{chain['id']}"
    for action in ("allow", "resume", "hide"):
        theirs = await client.post(f"{base}/{action}", headers=BOB)
        assert theirs.status_code == 404, (action, theirs.text)
        refused = await client.post(f"{base}/{action}", headers=ALICE)
        assert refused.status_code == 409, (action, refused.text)
        assert refused.json()["detail"] == {"error": "not_paused", "paused": None}
    missing = await client.post(
        f"/api/projects/{project_id}/chains/nope/allow", headers=ALICE
    )
    assert (missing.status_code, missing.json()) == (404, {"detail": "not found"})
    for action in ("stop", "resume"):
        theirs = await client.post(
            f"/api/projects/{project_id}/automatic/{action}", headers=BOB
        )
        assert theirs.status_code == 404
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    fake_openai.route(ASKED, ["Now."])
    fake_openai.route(ANSWERED, ["Ok."])
    await quiet(app)


async def test_the_feed_says_who_answers_whom_and_which_reply_it_is(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = await project_of(client, planner)
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Working", gate, " on it."])
    fake_openai.route(ANSWERED, ["Thanks."])
    async with open_feed(app) as feed:
        assert (await feed.event())["type"] == "snapshot"
        await ask(client, fake_openai, planner, "#2", "Year?")
        started = await feed.until("turn_started", chat=researcher)
        assert (started["origin"], started["project"], started["kind"]) == (
            "auto",
            project_id,
            "send",
        )
        assert started["for"] == {
            "id": planner,
            "number": 1,
            "title": "Planner",
            "kind": "answering",
        }
        assert (started["work"], started["reply"]) == ("answering", {"n": 1, "of": 10})
        assert started["title"] == "Researcher"
        snapshot = (await client.get("/api/projects/activity", headers=ALICE)).json()
        running = snapshot["projects"][project_id]["running"]
        assert (running["chat"], running["title"], running["work"], running["reply"]) == (
            researcher,
            "Researcher",
            "answering",
            {"n": 1, "of": 10},
        )
        busy = snapshot["chats"][researcher]
        assert (busy["busy"], busy["for"], busy["work"]) == ("auto", started["for"], "answering")
        gate.set()
        ended = await feed.until("turn_ended", chat=researcher)
        assert (ended["origin"], ended["outcome"]) == ("auto", "done")
        rerun = await feed.until("turn_started", chat=planner)
        assert (rerun["work"], rerun["reply"]) == ("continuing", {"n": 2, "of": 10})
        assert rerun["for"] == {
            "id": researcher,
            "number": 2,
            "title": "Researcher",
            "kind": "continuing",
        }
    await quiet(app)


async def test_a_slot_a_stopped_delivery_frees_is_taken_at_once(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    orchard = (
        await client.post("/api/projects", json={"name": "Orchard"}, headers=ALICE)
    ).json()["id"]
    body = {"endpoint_id": "ep-1", "model": "test-model", "project_id": orchard}
    other_planner, other_researcher = [
        (
            await client.post("/api/conversations", json={**body, "title": t}, headers=ALICE)
        ).json()["id"]
        for t in ("Planner", "Researcher")
    ]
    probe = ParkedProbe(monkeypatch, researcher)
    await ask(client, fake_openai, planner, "#2", "First?")
    await asyncio.wait_for(probe.entered.wait(), 5)
    await ask(client, fake_openai, other_planner, "#2", "Second?")
    await asyncio.sleep(0.05)
    assert (await detail(client, other_researcher))["automatic"]["cause"] == "server"
    # The person's own send stops the parked delivery; once it lets go of
    # its slot, the other project's question goes at once, never at the tick.
    fake_openai.route("mine first", ["Mine."])
    assert (await send(client, researcher, "mine first")).status_code == 201
    await asyncio.sleep(0.05)
    for _ in range(2):
        fake_openai.route(ASKED, ["Answered."])
        fake_openai.route(ANSWERED, ["Thanks."])
    dispatched = dispatches(monkeypatch)
    probe.release.set()
    await wait_until(lambda: other_researcher in dispatched, timeout=1.0)
    await quiet(app)


async def test_a_delivery_that_crashes_is_tried_again_later_not_at_once(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    tries: list[float] = []
    real = turnrun.plan_turn

    async def crashing(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("dispatch") is None:
            return await real(*args, **kwargs)  # the person's own send
        tries.append(asyncio.get_running_loop().time())
        raise RuntimeError("a bug")

    monkeypatch.setattr(turnrun, "plan_turn", crashing)
    await ask(client, fake_openai, planner, "#2", "Year?")
    await wait_until(lambda: bool(tries))
    await asyncio.sleep(0.03)
    assert len(tries) == 1  # backed off (RETRY_AFTER_S), not spinning
    monkeypatch.setattr(turnrun, "plan_turn", real)
    fake_openai.route(ASKED, ["Now."])
    fake_openai.route(ANSWERED, ["Ok."])
    await quiet(app)
    assert [p["state"] for p in await pieces(app)] == ["answered", "read"]
    assert researcher


async def test_a_turn_that_changed_files_tells_the_feed(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, _ = await garden(app, client, "Planner", "Researcher")
    project_id = await project_of(client, planner)
    # The person's own message: an automatic reply carries mail, so never writes.
    write = call("write_file", {"path": "year.txt", "content": "1999"}, call_id="w1")
    fake_openai.route("Write it", [{"tool_calls": [write]}], finish_reason="tool_calls")
    fake_openai.route("Write it", ["Written."])
    async with open_feed(app) as feed:
        assert (await feed.event())["type"] == "snapshot"
        assert (await send(client, planner, "Write it")).status_code == 201
        assert await feed.until("files", project=project_id) == {
            "type": "files",
            "project": project_id,
        }
    await quiet(app)


async def test_nothing_starts_in_a_chat_in_the_grace_after_a_turn_there_ends(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = await project_of(client, planner)
    await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    await ask(client, fake_openai, planner, "#2", "Year?")
    monkeypatch.setattr(scheduler_module, "USER_FIRST_GRACE_S", 0.4)
    fake_openai.route("my own", ["Mine."])
    assert (await send(client, researcher, "my own")).status_code == 201
    grace_ends = app.state.scheduler.grace_until[researcher]
    dispatched: list[float] = []
    real = hub.begin_preflight

    def timed(conversation_id: str, **kwargs: Any) -> Any:
        if conversation_id == researcher and kwargs.get("automatic"):
            dispatched.append(time.monotonic())
        return real(conversation_id, **kwargs)

    monkeypatch.setattr(hub, "begin_preflight", timed)
    fake_openai.route(ASKED, ["Now."])
    fake_openai.route(ANSWERED, ["Ok."])
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    await wait_until(lambda: bool(dispatched))  # the grace's end wakes
    assert dispatched[0] >= grace_ends  # the person may send again first
    await quiet(app)


async def test_a_turn_reaped_before_its_first_step_frees_its_slot(
    automatic: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    real = hub.start
    reaped: list[str] = []

    def reaping(conversation_id: str, factory: Any, **kwargs: Any) -> Any:
        generation = real(conversation_id, factory, **kwargs)
        if kwargs.get("origin") == "auto" and not reaped:
            reaped.append(generation.id)
            hub.cancel(conversation_id, reason="preempted")  # before its first step
        return generation

    monkeypatch.setattr(hub, "start", reaping)
    fake_openai.route(ASKED, ["Second time lucky."])
    fake_openai.route(ANSWERED, ["Ok."])
    await ask(client, fake_openai, planner, "#2", "Year?")
    await quiet(app)
    assert reaped and [p["state"] for p in await pieces(app)] == ["answered", "read"]
    assert researcher


async def test_an_undo_while_a_question_waits_its_turn_never_sends_it_back(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    fake_openai.route("critic's own", ["Critic's reply."])
    assert (await send(client, critic, "critic's own")).status_code == 201
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Slow", gate, " one."])
    fake_openai.route(ASKED, ["Critic answers."])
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
    # Critic's question waits behind Researcher's; an Undo there meanwhile
    # moves Critic's epoch before anything captured it.
    assert (
        await client.post(f"/api/conversations/{critic}/undo", json={}, headers=ALICE)
    ).status_code == 200
    gate.set()
    await quiet(app)
    requests = [p for p in await pieces(app) if p["kind"] == "request"]
    assert [(p["state"], p["hold"]) for p in requests] == [("answered", None), ("answered", None)]


async def test_an_answer_too_long_for_the_asker_is_held_out_of_room(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    (researcher,) = await garden(app, client, "Researcher")
    planner = await small_chat(
        app, client, fake_openai, researcher, "Planner", context_length=8192, max_output_tokens=512
    )
    fake_openai.route(ASKED, ["word " * 12000])
    asked = await ask(client, fake_openai, planner, "#1", "Tell me everything?")
    await quiet(app)
    request, reply = await pieces(app)
    assert (request["id"], request["state"]) == (asked["id"], "answered")
    assert (reply["kind"], reply["state"], reply["hold"]) == (
        "answer",
        "queued",
        "failed:out_of_room",
    )
    assert [r["origin"] for r in await turn_rows(app, planner) if r["role"] == "user"] == [None]


async def test_an_undo_never_cancels_an_automatic_answer_to_another_question(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    project_id = await project_of(client, planner)
    await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    await ask(client, fake_openai, planner, "#2", "Planner's?")
    first = next(p for p in await pieces(app) if p["kind"] == "request")
    await ask(client, fake_openai, critic, "#2", "Critic's?")
    # Researcher answers Planner's question first; Critic's waits.
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Answering Planner", gate, "."])
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    generation = await running_in(researcher)
    assert generation.holder["targets"] == [first["id"]]
    # Critic's asking turn undone: its question withdrawn, never Planner's answer.
    assert (
        await client.post(f"/api/conversations/{critic}/undo", json={}, headers=ALICE)
    ).status_code == 200
    assert not generation.cancelled
    fake_openai.route(ANSWERED, ["Ok."])
    gate.set()
    await quiet(app)
    assert generation.events[-1]["type"] == "done"


async def test_a_preflight_sweep_puts_a_leftover_automatic_turns_mail_back_unpaused(
    automatic: App, fake_openai: RoutedFake
) -> None:
    from test_automatic_restart import killed_automatic_turn

    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = await project_of(client, planner)
    await client.post(f"/api/projects/{project_id}/automatic/stop", headers=ALICE)
    asked = await ask(client, fake_openai, planner, "#2", "Year?")
    await killed_automatic_turn(app, researcher, asked["id"], steps=True)
    fake_openai.route("mine now", ["Mine."])
    assert (await send(client, researcher, "mine now")).status_code == 201
    (request,) = await pieces(app)
    assert (request["state"], request["hold"]) == ("queued", None)
    (chain,) = await chains(app)
    assert chain["paused"] is None
    assert [r["content"] for r in await turn_rows(app, researcher)] == ["mine now", "Mine."]
    fake_openai.route(ASKED, ["Now."])
    fake_openai.route(ANSWERED, ["Ok."])
    await client.post(f"/api/projects/{project_id}/automatic/resume", headers=ALICE)
    await quiet(app)


async def test_an_automatic_turn_never_titles_a_chat(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, untitled = await garden(app, client, "Planner", None)
    fake_openai.route(ASKED, ["An answer."])
    fake_openai.route(ANSWERED, ["Ok."])
    await ask(client, fake_openai, planner, "#2", "Year?")
    await quiet(app)
    assert (await detail(client, untitled))["title"] == "New conversation"


async def test_project_mode_off_between_steps_puts_the_question_back_paused(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    listing = call("list_chats", {}, call_id="l1")
    gate = asyncio.Event()
    fake_openai.route(
        ASKED, ["Looking", gate, {"tool_calls": [listing]}], finish_reason="tool_calls"
    )
    await ask(client, fake_openai, planner, "#2", "Who's here?")
    generation = await running_in(researcher)
    await wait_until(lambda: generation.turn_id is not None)
    await execute(app, "UPDATE app_settings SET value = 'off' WHERE key = 'project_mode'")
    gate.set()
    await wait_until(lambda: generation.done)
    assert generation.events[-1]["error"] == "project_mode_off"
    assert generation.events[-1]["outcome"] == "paused"
    (request,) = await pieces(app)
    assert (request["state"], request["hold"]) == ("queued", None)
    assert (await chains(app))[0]["paused"] == "mode_off"
    await execute(app, "UPDATE app_settings SET value = 'on' WHERE key = 'project_mode'")


async def test_the_sweep_runs_by_the_clock_however_often_the_scheduler_is_woken(
    automatic: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = automatic
    scheduler = app.state.scheduler
    swept: list[float] = []
    real = scheduler._sweep_stranded

    async def counted(conn: Any) -> None:
        swept.append(asyncio.get_running_loop().time())
        await real(conn)

    monkeypatch.setattr(scheduler, "_sweep_stranded", counted)
    monkeypatch.setattr(scheduler_module, "SAFETY_TICK_S", 0.2)
    loop = asyncio.get_running_loop()
    until = loop.time() + 0.7
    while loop.time() < until:
        scheduler.wake()  # busier than the tick: a wake every 50 ms
        await asyncio.sleep(0.05)
    assert swept


async def test_undo_of_an_automatic_answer_tells_the_feed_what_waits_again(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = await project_of(client, planner)
    fake_openai.route(ASKED, ["1999."])
    fake_openai.route(ANSWERED, ["Thanks."])
    await ask(client, fake_openai, planner, "#2", "Year?")
    await quiet(app)
    seen = await client.put(f"/api/conversations/{planner}/seen", json={}, headers=ALICE)
    assert seen.status_code == 200
    async with open_feed(app) as feed:
        state = await feed.until("snapshot")
        assert project_id not in state["projects"]
        undone = await client.post(f"/api/conversations/{researcher}/undo", json={}, headers=ALICE)
        assert undone.status_code == 200, undone.text
        # The question waits for the person again; the asker is told.
        told = await feed.until("chat", chat=planner)
        assert told["unread"] is True and told["waiting_answers"] == 1
        needs = await feed.until("project", project=project_id)
        assert needs["needs_you"] == 1


async def test_the_feed_hears_of_a_turns_writes_as_they_commit(
    automatic: App, fake_openai: RoutedFake
) -> None:
    app, client = automatic
    planner, _ = await garden(app, client, "Planner", "Researcher")
    project_id = await project_of(client, planner)
    write = call("write_file", {"path": "year.txt", "content": "1999"}, call_id="w1")
    gate = asyncio.Event()
    fake_openai.route("Write it", [{"tool_calls": [write]}], finish_reason="tool_calls")
    fake_openai.route("Write it", ["Written", gate, "."])
    async with open_feed(app) as feed:
        assert (await feed.event())["type"] == "snapshot"
        sending = asyncio.create_task(send(client, planner, "Write it"))
        try:
            await feed.until("files", project=project_id)
            running = hub.get(planner)
            assert running is not None and not running.done  # not waiting for its end
        finally:
            gate.set()
        assert (await sending).status_code == 201
    await quiet(app)
