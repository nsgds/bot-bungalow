"""M20: Regenerate the latest reply — Undo's take-back without touching the
draft, then a send of the same message (its text, uploads and level), the
``reply_regenerated`` notice on every answer and refusal after the take-back,
and every exit before the generation starts returning the text to the
draft."""

import asyncio
import json
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import as_user, seed_model, upload_attachment
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_revert import content
from test_tool_loop import answer
from test_tool_turns import project_chat_with_sent_file
from test_undo import ALICE, detail, rows, send, start, undo
from test_write_loop import file_of, replace
from test_write_undo import entry_exists, file_changes, written_turn

from bungalow import turnrun
from bungalow.db import connect, db_path
from bungalow.routes import conversations as conversations_module

JSON = {"Content-Type": "application/json"}
HAIKU = "Write a haiku about rain"
PREFIX = "Write a haiku about"


async def regenerate(
    client: httpx.AsyncClient, cid: str, body: dict[str, Any] | None = None, **extra: Any
) -> httpx.Response:
    if body is None:
        latest = (await detail(client, cid))["messages"]
        user = next(m for m in reversed(latest) if m["role"] == "user")
        body = {"user_id": user["id"], "reply_id": latest[-1]["id"]}
    return await client.post(
        f"/api/conversations/{cid}/regenerate", json={**body, **extra}, headers=ALICE | JSON
    )


async def put_draft(client: httpx.AsyncClient, cid: str, text: str) -> None:
    response = await client.put(
        f"/api/conversations/{cid}/draft", json={"draft": text}, headers=ALICE
    )
    assert response.status_code == 200, response.text


def codes(body: dict[str, Any]) -> list[str]:
    return [notice["code"] for notice in body.get("notices", [])]


async def test_regenerate_sends_the_same_message_again_and_keeps_the_draft(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app, preset="dial_reasoning_effort")
    cid = await start(client)
    upload = await upload_attachment(client, b"a note", filename="note.txt")
    first = await send(client, cid, HAIKU, attachment_ids=[upload["id"]], reasoning_level="high")
    await put_draft(client, cid, PREFIX)
    requests = len(fake_openai.completion_bodies())

    response = await regenerate(client, cid)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["user_message"]["content"] == HAIKU
    assert body["user_message"]["reasoning_level"] == "high"
    assert body["user_message"]["id"] != first["user_message"]["id"]
    assert codes(body) == ["reply_regenerated"]
    assert len(fake_openai.completion_bodies()) == requests + 1
    assert fake_openai.last_body()["reasoning_effort"] == "high"
    after = await detail(client, cid)
    assert [m["role"] for m in after["messages"]] == ["user", "assistant"]
    assert after["messages"][1]["id"] != first["assistant_message"]["id"]
    assert [a["id"] for a in after["messages"][0]["attachments"]] == [upload["id"]]
    assert after["draft"] == PREFIX  # never claimed as the re-send's own autosave


async def test_a_level_offered_no_more_regenerates_at_the_default(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app, preset="dial_reasoning_effort")
    cid = await start(client)
    await send(client, cid, HAIKU, reasoning_level="high")
    fragments = {"low": {"reasoning_effort": "low"}, "medium": {"reasoning_effort": "medium"}}
    db_rows = await rows(app, "SELECT id FROM model_settings")
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(
            "UPDATE model_settings SET reasoning_levels = ?, reasoning_fragments = ? WHERE id = ?",
            (json.dumps(["low", "medium"]), json.dumps(fragments), db_rows[0]["id"]),
        )
        await db.commit()
    finally:
        await db.close()
    response = await regenerate(client, cid)
    assert response.status_code == 201, response.text
    assert response.json()["user_message"]["reasoning_level"] == "medium"
    assert fake_openai.last_body()["reasoning_effort"] == "medium"


async def test_a_turn_no_longer_the_latest_is_stale_and_nothing_changes(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    old = await send(client, cid, "first")
    await send(client, cid, "second")
    before = await detail(client, cid)
    named = {"user_id": old["user_message"]["id"], "reply_id": old["assistant_message"]["id"]}
    response = await regenerate(client, cid, named)
    assert response.status_code == 409
    assert response.json() == {"detail": {"error": "stale"}}
    named["user_id"] = before["messages"][2]["id"]
    response = await regenerate(client, cid, named)
    assert response.json() == {"detail": {"error": "stale"}}
    assert await detail(client, cid) == before


async def test_a_model_down_refuses_before_the_take_back(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, HAIKU)
    before = await detail(client, cid)
    fake_openai.models = ["another-model"]
    response = await regenerate(client, cid)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["error"] == "model_unavailable"
    assert await detail(client, cid) == before


async def test_a_refusal_after_the_take_back_returns_the_message_to_the_draft(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """The fit check runs after the take-back: the model's window shrank since.
    The text goes to the draft (merged above a prefix draft, never claiming
    it), the upload back as a chip, and the notice says the reply went."""
    await seed_model(app)
    cid = await start(client)
    upload = await upload_attachment(client, b"a note", filename="note.txt")
    await send(client, cid, HAIKU, attachment_ids=[upload["id"]])
    await put_draft(client, cid, PREFIX)
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("UPDATE model_settings SET context_length = 4200")
        await db.commit()
    finally:
        await db.close()
    response = await regenerate(client, cid)
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["detail"]["error"] == "context_overflow"
    assert body["draft"] == f"{HAIKU}\n{PREFIX}"
    assert body["attachment_ids"] == [upload["id"]]
    assert [a["filename"] for a in body["attachments"]] == ["note.txt"]
    assert codes(body) == ["reply_regenerated"]
    after = await detail(client, cid)
    assert after["messages"] == []
    assert after["draft"] == f"{HAIKU}\n{PREFIX}"
    linked = await rows(app, "SELECT message_id FROM attachments WHERE id = ?", upload["id"])
    assert linked[0]["message_id"] is None


async def test_an_undo_during_the_probe_stores_the_text(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """A second device's Undo lands inside the re-send's probe: the task
    refuses to insert (conversation_changed), and the text no client holds is
    already in the draft, under what Undo returned, and never twice."""
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, "first")
    await send(client, cid, HAIKU)
    body = None
    latest = (await detail(client, cid))["messages"]
    body = {"user_id": latest[2]["id"], "reply_id": latest[3]["id"]}
    fake_openai.models_delay_s = 0.5
    task = asyncio.create_task(regenerate(client, cid, body))
    await asyncio.sleep(0.75)  # past the first probe and the take-back, inside the second
    assert not conversations_module._in_flight(cid)
    fake_openai.models_delay_s = 0.0
    assert (await undo(client, cid)).status_code == 200
    response = await task
    assert response.status_code == 409, response.text
    assert response.json()["error"] == "conversation_changed"
    assert response.json()["draft"] == f"first\n{HAIKU}"
    after = await detail(client, cid)
    assert after["messages"] == []
    assert after["draft"] == f"first\n{HAIKU}"


async def test_the_only_turn_keeps_a_typed_title_and_retitles_an_automatic_one(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    auto = await start(client)
    await send(client, auto, HAIKU)
    assert (await regenerate(client, auto)).status_code == 201
    assert (await detail(client, auto))["title"] == HAIKU

    typed = await start(client)
    response = await client.put(
        f"/api/conversations/{typed}", json={"title": "Poems"}, headers=ALICE
    )
    assert response.status_code == 200, response.text
    await send(client, typed, HAIKU)
    assert (await regenerate(client, typed)).status_code == 201
    assert (await detail(client, typed))["title"] == "Poems"


async def test_regenerate_is_owner_scoped(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, HAIKU)
    latest = (await detail(client, cid))["messages"]
    response = await client.post(
        f"/api/conversations/{cid}/regenerate",
        json={"user_id": latest[0]["id"], "reply_id": latest[1]["id"]},
        headers=as_user("bob") | JSON,
    )
    assert response.status_code == 404
    assert len((await detail(client, cid))["messages"]) == 2


async def test_a_failure_during_the_generation_returns_the_text_and_says_the_reply_went(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, HAIKU)
    await put_draft(client, cid, PREFIX)
    fake_openai.fail_status = 500
    response = await regenerate(client, cid)
    assert response.status_code == 502, response.text
    body = response.json()
    assert body["draft"] == f"{HAIKU}\n{PREFIX}"
    assert codes(body) == ["reply_regenerated"]
    after = await detail(client, cid)
    assert after["messages"] == []
    assert after["draft"] == f"{HAIKU}\n{PREFIX}"


class _ParkedPlanProbe:
    """Holds the re-send's probe (``plan_turn``'s), never the route's own."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, where: Any) -> None:
        self.entered = 0
        self.release = asyncio.Event()
        real = where.check_availability

        async def parked(*args: Any, **kwargs: Any) -> Any:
            self.entered += 1
            await self.release.wait()
            return await real(*args, **kwargs)

        monkeypatch.setattr(where, "check_availability", parked)

    async def parked(self) -> None:
        for _ in range(500):
            if self.entered:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("the probe was never reached")


async def stop(client: httpx.AsyncClient, cid: str, send_id: str) -> None:
    response = await client.post(
        f"/api/conversations/{cid}/cancel", json={"send_id": send_id}, headers=ALICE
    )
    assert response.status_code == 200, response.text


async def test_a_stop_after_the_take_back_puts_the_message_in_the_composer(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app)
    cid = await start(client)
    upload = await upload_attachment(client, b"a note", filename="note.txt")
    await send(client, cid, HAIKU, attachment_ids=[upload["id"]])
    await put_draft(client, cid, PREFIX)
    probe = _ParkedPlanProbe(monkeypatch, turnrun)
    task = asyncio.create_task(regenerate(client, cid, send_id="r1"))
    try:
        await probe.parked()
        await stop(client, cid, "r1")
    finally:
        probe.release.set()
    body = (await task).json()
    assert body["cancelled"] is True
    assert body["draft"] == f"{HAIKU}\n{PREFIX}"
    assert body["attachment_ids"] == [upload["id"]]
    assert codes(body) == ["reply_regenerated"]
    after = await detail(client, cid)
    assert after["messages"] == []
    assert after["draft"] == f"{HAIKU}\n{PREFIX}"


async def test_a_stop_before_the_take_back_keeps_the_reply(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, HAIKU)
    before = await detail(client, cid)
    probe = _ParkedPlanProbe(monkeypatch, conversations_module)
    task = asyncio.create_task(regenerate(client, cid, send_id="r1"))
    try:
        await probe.parked()
        await stop(client, cid, "r1")
    finally:
        probe.release.set()
    assert (await task).json() == {"cancelled": True, "kept": True}
    assert await detail(client, cid) == before


async def test_never_behind_the_summary(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, "one")
    await send(client, cid, "two")
    ids = [m["id"] for m in (await detail(client, cid))["messages"]]
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(
            "UPDATE conversations SET summary = 's', summary_upto_message_id = ?,"
            " summary_created_at = '2026-12-23T00:00:00+00:00' WHERE id = ?",
            (ids[2], cid),
        )
        await db.commit()
    finally:
        await db.close()
    before = await detail(client, cid)
    response = await regenerate(client, cid)
    assert response.json() == {"detail": {"error": "behind_summary"}}
    assert await detail(client, cid) == before


async def test_a_reply_that_changed_files_has_them_taken_back_first(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    project_id, cid, sent = await written_turn(app, client, fake_openai)
    plan = await file_of(app, "plan.md")
    named = {"user_id": sent["turn_id"], "reply_id": sent["assistant_message"]["id"]}
    first = (await file_changes(client, cid)).json()["digest"]
    await replace(app, client, project_id, b"yours now\n", "notes/plan.md")
    refused = await regenerate(client, cid, named, files=first)
    assert refused.json() == {"detail": {"error": "files_changed"}}
    assert len((await detail(client, cid))["messages"]) == 5  # nothing taken back

    digest = (await file_changes(client, cid)).json()["digest"]
    answer(fake_openai, "nothing to change")
    response = await regenerate(client, cid, named, files=digest)
    assert response.status_code == 201, response.text
    body = response.json()
    notice = next(n for n in body["notices"] if n["code"] == "reply_regenerated")
    assert {item["path"] for item in notice["files"]["removed"]} == {"new.md"}
    assert [item["path"] for item in notice["files"]["kept"]] == ["notes/plan.md"]
    assert not await entry_exists(app, "new.md")
    assert await content(app, plan) == b"yours now\n"  # the later change kept
    assert body["user_message"]["content"] == "change things"


async def test_an_upload_whose_file_was_deleted_refuses_with_nothing_changed(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    project_id, cid, entry, row = await project_chat_with_sent_file(app, client)
    response = await client.delete(
        f"/api/projects/{project_id}/entries/{entry['id']}", headers=ALICE | JSON
    )
    assert response.status_code == 204, response.text
    before = await detail(client, cid)
    refused = await regenerate(client, cid)
    assert refused.status_code == 409, refused.text
    assert refused.json() == {
        "detail": {
            "error": "attachment_gone",
            "dropped": [{"id": row["id"], "filename": row["filename"], "why": "file_deleted"}],
        }
    }
    assert await detail(client, cid) == before
    linked = await rows(app, "SELECT message_id FROM attachments WHERE id = ?", row["id"])
    assert linked[0]["message_id"] is not None


async def test_an_empty_reply_regenerates_and_a_user_row_alone_does_not(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    fake_openai.script_stream([""])
    await send(client, cid, HAIKU)
    response = await regenerate(client, cid)
    assert response.status_code == 201, response.text
    assert response.json()["assistant_message"]["content"] != ""
    reply = (await detail(client, cid))["messages"][1]["id"]
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("DELETE FROM messages WHERE id = ?", (reply,))
        await db.commit()
    finally:
        await db.close()
    before = await detail(client, cid)
    user = before["messages"][0]["id"]
    response = await regenerate(client, cid, {"user_id": user, "reply_id": user})
    assert response.json() == {"detail": {"error": "not_regenerable"}}
    assert await detail(client, cid) == before


async def test_a_forks_copied_turn_is_not_regenerable(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, HAIKU)
    source = (await detail(client, cid))["messages"]
    response = await client.post(
        f"/api/conversations/{cid}/fork",
        json={"at_message_id": source[-1]["id"], "endpoint_id": "ep-1", "model": "test-model"},
        headers=ALICE,
    )
    assert response.status_code == 201, response.text
    made = response.json()["id"]
    copy = await detail(client, made)
    assert copy["messages"][0]["copied"] is True
    response = await regenerate(client, made)
    assert response.json() == {"detail": {"error": "not_regenerable"}}
    assert await detail(client, made) == copy


async def test_an_unexpected_failure_after_the_take_back_keeps_the_text(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, HAIKU)
    await put_draft(client, cid, PREFIX)

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(turnrun, "_plan", broken)
    real = conversations_module._return_to_draft
    locked = [True]

    async def once_locked(*args: Any, **kwargs: Any) -> Any:
        if locked.pop() if locked else False:
            raise aiosqlite.OperationalError("database is locked")
        return await real(*args, **kwargs)

    monkeypatch.setattr(conversations_module, "_return_to_draft", once_locked)
    response = await regenerate(client, cid)
    assert response.status_code == 500, response.text
    body = response.json()
    assert body["detail"] == {"error": "regenerate_failed"}
    assert body["draft"] == f"{HAIKU}\n{PREFIX}"
    assert codes(body) == ["reply_regenerated"]
    after = await detail(client, cid)
    assert after["messages"] == []
    assert after["draft"] == f"{HAIKU}\n{PREFIX}"


async def test_a_request_cancelled_after_the_take_back_keeps_the_text(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, HAIKU)
    probe = _ParkedPlanProbe(monkeypatch, turnrun)
    task = asyncio.create_task(regenerate(client, cid))
    await probe.parked()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    after = await detail(client, cid)
    assert after["messages"] == []
    assert after["draft"] == HAIKU


async def test_the_text_is_stored_from_the_take_back_until_the_new_turn_has_it(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What a kill at that point would leave: read from the database while
    the re-send is held at its probe."""
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, HAIKU)
    await put_draft(client, cid, PREFIX)
    probe = _ParkedPlanProbe(monkeypatch, turnrun)
    task = asyncio.create_task(regenerate(client, cid))
    await probe.parked()
    held = await detail(client, cid)
    assert (held["messages"], held["draft"]) == ([], f"{HAIKU}\n{PREFIX}")
    probe.release.set()
    assert (await task).status_code == 201
    after = await detail(client, cid)
    assert [m["content"] for m in after["messages"]][:1] == [HAIKU]
    assert after["draft"] == PREFIX


@pytest.mark.parametrize("fails", [False, True])
async def test_another_devices_draft_meanwhile_costs_neither_text(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    fails: bool,
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, HAIKU)
    probe = _ParkedPlanProbe(monkeypatch, turnrun)
    task = asyncio.create_task(regenerate(client, cid))
    await probe.parked()
    await put_draft(client, cid, "typed on the laptop")
    if fails:
        monkeypatch.setattr(
            conversations_module.hub, "start", lambda *_, **__: (_ for _ in ()).throw(RuntimeError)
        )
    probe.release.set()
    response = await task
    after = await detail(client, cid)
    if fails:
        assert response.status_code == 500, response.text
        assert after["draft"] == f"{HAIKU}\ntyped on the laptop"
    else:
        assert response.status_code == 201, response.text
        assert after["draft"] == "typed on the laptop"


async def test_never_taken_back_under_another_generation(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, HAIKU)
    before = await detail(client, cid)
    real = conversations_module.check_availability
    release = asyncio.Event()

    async def held(generation: Any) -> None:
        await release.wait()

    async def probe(*args: Any, **kwargs: Any) -> Any:
        conversations_module.hub.start(cid, held, uid="alice")
        return await real(*args, **kwargs)

    monkeypatch.setattr(conversations_module, "check_availability", probe)
    try:
        response = await regenerate(client, cid)
    finally:
        release.set()
    assert response.status_code == 409, response.text
    assert response.json() == {"detail": {"error": "already_generating"}}
    for _ in range(200):
        generation = conversations_module.hub.get(cid)
        if generation is None or generation.done:
            break
        await asyncio.sleep(0.01)
    after = await detail(client, cid)
    assert after["messages"] == before["messages"]


async def test_a_request_cancelled_while_the_new_reply_runs_leaves_the_draft(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    cid = await start(client)
    await send(client, cid, HAIKU)
    await put_draft(client, cid, PREFIX)
    fake_openai.delay_s = 0.5
    task = asyncio.create_task(regenerate(client, cid))
    for _ in range(500):
        if conversations_module.hub.get(cid) is not None:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("the generation never started")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(500):
        generation = conversations_module.hub.get(cid)
        if generation is None or generation.done:
            break
        await asyncio.sleep(0.01)
    after = await detail(client, cid)
    assert [m["role"] for m in after["messages"]] == ["user", "assistant"]
    assert after["draft"] == PREFIX
