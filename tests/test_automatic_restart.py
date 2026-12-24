"""Automatic replies across a restart and at shutdown: every run of replies
with work waiting pauses at startup and nothing resumes on its own; an
automatic turn a hard kill left — with steps, or its start row alone — is
taken back at startup, what it carried waiting again; a lone automatic start
row is never taken back by a pre-flight sweep (it may be a live turn); the
drain puts a running automatic turn's mail back, its run paused, and the
scheduler never cancels a delivery itself; mail a turn no sweep could take
back sent is withdrawn."""

import asyncio
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from automatic_fixtures import ASKED, RoutedFake, chains, pieces, running_in, turn_rows
from conftest import app_with
from mail_fixtures import app_db, now
from test_answering import ask
from test_files_upload import execute, query
from test_messaging import garden
from test_tool_loop import wait_until

from bungalow import scheduler as scheduler_module
from bungalow import turns
from bungalow.streamhub import hub


@pytest.fixture
def fake_openai() -> RoutedFake:
    return RoutedFake(models=["test-model"])


async def killed_automatic_turn(app: Any, chat: str, mail_id: str, *, steps: bool) -> str:
    """What a hard kill leaves of an automatic turn carrying ``mail_id``: its
    start row, the piece delivered in it, and — ``steps`` — a step row."""
    row_id = uuid4().hex
    chain = (await query(app, "SELECT chain_id FROM mail WHERE id = ?", mail_id))[0][0]
    await execute(
        app,
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id, origin,"
        " chain_id) VALUES (?, ?, 'user', '', ?, ?, 'auto', ?)",
        row_id,
        chat,
        now(),
        row_id,
        chain,
    )
    await execute(
        app,
        "UPDATE mail SET state = 'delivered', delivered_in_message_id = ?, delivered_at = ?"
        " WHERE id = ?",
        row_id,
        now(),
        mail_id,
    )
    if steps:
        await execute(
            app,
            "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id,"
            " tool_calls) VALUES (?, ?, 'assistant', '', ?, ?, '[]')",
            uuid4().hex,
            chat,
            now(),
            row_id,
        )
    return row_id


@pytest.mark.parametrize("steps", [True, False])
async def test_a_killed_automatic_turn_is_taken_back_at_startup_and_its_run_paused(
    tmp_path: Path, fake_openai: RoutedFake, steps: bool
) -> None:
    async with app_with(tmp_path, fake_openai) as (app, client):
        planner, researcher = await garden(app, client, "Planner", "Researcher")
        asked = await ask(client, fake_openai, planner, "#2", "Year?")
        await killed_automatic_turn(app, researcher, asked["id"], steps=steps)
    async with app_with(tmp_path, fake_openai) as (app, client):
        assert await turn_rows(app, researcher) == []
        (request,) = await pieces(app)
        assert (request["state"], request["hold"], request["delivered_in_message_id"]) == (
            "queued",
            None,
            None,
        )
        (chain,) = await chains(app)
        assert (chain["paused"], chain["used"]) == ("restart", 0)
        assert (await query(app, "SELECT draft FROM conversations WHERE id = ?", researcher)) == [
            (None,)
        ]


async def test_a_preflight_sweep_never_takes_a_lone_automatic_row_back(
    tmp_path: Path, fake_openai: RoutedFake
) -> None:
    async with app_with(tmp_path, fake_openai) as (app, client):
        planner, researcher = await garden(app, client, "Planner", "Researcher")
        asked = await ask(client, fake_openai, planner, "#2", "Year?")
        row = await killed_automatic_turn(app, researcher, asked["id"], steps=False)
        conn = await app_db(app)
        try:
            swept = await turns.sweep_unfinished(conn, app.state.settings.data_dir, researcher)
        finally:
            await conn.close()
        # It may be a turn still running: only startup, when nothing runs, sweeps it.
        assert swept.count == 0
        assert [r["id"] for r in await turn_rows(app, researcher)] == [row]
        assert (await pieces(app))[0]["state"] == "delivered"
        await execute(app, "DELETE FROM messages WHERE id = ?", row)
        await execute(app, "UPDATE mail SET state = 'queued', delivered_at = NULL")


async def test_mail_a_turn_no_sweep_could_take_back_sent_is_withdrawn_at_startup(
    tmp_path: Path, fake_openai: RoutedFake
) -> None:
    async with app_with(tmp_path, fake_openai) as (app, client):
        planner, _ = await garden(app, client, "Planner", "Researcher")
        asked = await ask(client, fake_openai, planner, "#2", "Year?")
        await execute(
            app,
            "UPDATE mail SET state = 'pending', queued_at = NULL, sender_turn_id = 'gone'"
            " WHERE id = ?",
            asked["id"],
        )
    async with app_with(tmp_path, fake_openai) as (app, _):
        (request,) = await pieces(app)
        assert (request["state"], request["reason"]) == ("withdrawn", "restart")


async def test_shutdown_drains_a_running_automatic_turn_back_and_pauses_its_run(
    tmp_path: Path, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scheduler_module, "USER_FIRST_GRACE_S", 0.02)
    gate = asyncio.Event()
    fake_openai.route(ASKED, ["Half", gate, " done"])
    stopped: list[Any] = []
    async with app_with(tmp_path, fake_openai, automatic=True) as (app, client):
        planner, researcher = await garden(app, client, "Planner", "Researcher")
        asked = await ask(client, fake_openai, planner, "#2", "Year?")
        generation = await running_in(researcher)
        await wait_until(lambda: generation.turn_id is not None)
        real_stop = app.state.scheduler.stop

        def spied_stop() -> None:
            real_stop()
            # Stopping the scheduler cancels nothing: the drain does, after.
            stopped.append(generation.cancelled)

        monkeypatch.setattr(app.state.scheduler, "stop", spied_stop)
    gate.set()
    assert stopped == [False]
    assert generation.cancel_reason == "drain"
    assert generation.events[-1]["outcome"] == "paused"
    async with app_with(tmp_path, fake_openai) as (app, _):
        (request,) = await pieces(app)
        assert (request["id"], request["state"], request["hold"]) == (asked["id"], "queued", None)
        (chain,) = await chains(app)
        assert (chain["paused"], chain["used"]) == ("restart", 0)
        assert await turn_rows(app, researcher) == []
    assert hub.get(researcher) is None


@pytest.mark.parametrize("steps", [True, False])
async def test_a_turn_the_startup_sweep_could_not_take_back_still_waits_for_resume(
    tmp_path: Path, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch, steps: bool
) -> None:
    async with app_with(tmp_path, fake_openai) as (app, client):
        planner, researcher = await garden(app, client, "Planner", "Researcher")
        asked = await ask(client, fake_openai, planner, "#2", "Year?")
        await killed_automatic_turn(app, researcher, asked["id"], steps=steps)
    real = turns.return_turn
    failed: list[int] = []

    async def once(*args: Any, **kwargs: Any) -> Any:
        if not failed:
            failed.append(1)  # a revert that fails once, at startup
            raise OSError("revert failed")
        return await real(*args, **kwargs)

    monkeypatch.setattr(turns, "return_turn", once)
    monkeypatch.setattr(scheduler_module, "SAFETY_TICK_S", 0.05)
    monkeypatch.setattr(scheduler_module, "USER_FIRST_GRACE_S", 0.02)
    fake_openai.route(ASKED, ["Answered with no Resume."])
    async with app_with(tmp_path, fake_openai, automatic=True) as (app, _):
        assert failed
        (chain,) = await chains(app)
        assert chain["paused"] == "restart"
        # The tick's sweep takes the turn back (its start row alone too: no
        # generation holds the chat); its question waits, paused.

        async def back() -> bool:
            return (await pieces(app))[0]["state"] == "queued"

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5.0
        while not await back():
            assert loop.time() < deadline, "never swept"
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.2)
        assert hub.get(researcher) is None
        assert await turn_rows(app, researcher) == []
        (request,) = await pieces(app)
        assert (request["state"], request["hold"]) == ("queued", None)
        (chain,) = await chains(app)
        assert (chain["paused"], chain["used"]) == ("restart", 0)
