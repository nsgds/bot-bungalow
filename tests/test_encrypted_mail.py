"""Encrypted projects (E3): mail between the chats of an encrypted project,
sealed at rest, and the chain key that lets its automatic replies run for a
while after the person's turn — armed only while that unlock lives, paused
``key`` when it is gone (Lock, password change, delete, deadline), never
reachable by a request without the cookie, dropped once the chain stops."""

import asyncio
import dataclasses
import functools
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from automatic_fixtures import ANSWERED, ASKED, FAILED, RoutedFake, automatic_app, quiet
from conftest import as_user, seed_model
from fastapi import FastAPI
from test_answering import ask
from test_encrypted_files import assert_nowhere, crypto_sealed, rows
from test_encrypted_projects import (  # noqa: F401 (fast_kdf: autouse)
    JSON,
    PASSWORD,
    allow,
    create,
    fast_kdf,
    https_client,
)
from test_files_upload import execute
from test_messaging import pass_note
from test_messaging_tools import titled
from test_tool_loop import answer, call, send, step, wait_until

from bungalow import encryption, feed, keyring, mail, turnrun
from bungalow.db import connect, db_path
from bungalow.identity import Identity
from bungalow.streamhub import hub

App = tuple[FastAPI, httpx.AsyncClient]


@pytest.fixture
def canary() -> str:
    return "canary-" + uuid.uuid4().hex


@pytest.fixture
def fake_openai() -> RoutedFake:
    return RoutedFake(models=["test-model"])


@pytest.fixture
async def running(
    tmp_path: Path, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[App]:
    async with (
        automatic_app(tmp_path, fake_openai, monkeypatch) as (app, _),
        await https_client(app) as web,
    ):
        yield app, web


async def vault_garden(app: FastAPI, web: httpx.AsyncClient, *titles: str) -> tuple[str, list[str]]:
    await allow(app, "alice")
    await seed_model(app, context_length=65536, max_output_tokens=4096)
    await execute(app, "UPDATE model_settings SET tools = 1")
    created = await create(web)
    assert created.status_code == 201, created.text
    pid = created.json()["id"]
    return pid, [await titled(web, pid, title) for title in titles]


async def pieces(app: FastAPI) -> list[dict[str, Any]]:
    """The mail, sealed fields left sealed."""
    found = await rows(app, "SELECT id, kind, state FROM mail ORDER BY number")
    return [dict(zip(("id", "kind", "state"), row, strict=True)) for row in found]


async def chain_rows(app: FastAPI) -> list[tuple[Any, ...]]:
    return await rows(app, "SELECT id, paused FROM mail_chains ORDER BY created_at, rowid")


def lock(web: httpx.AsyncClient, pid: str) -> Any:
    return web.post(f"/api/projects/{pid}/lock", headers=as_user("alice") | JSON)


async def unlock(web: httpx.AsyncClient, pid: str) -> None:
    response = await web.post(
        f"/api/projects/{pid}/unlock", json={"password": PASSWORD}, headers=as_user("alice")
    )
    assert response.status_code == 200, response.text


async def resume(web: httpx.AsyncClient, pid: str) -> httpx.Response:
    return await web.post(f"/api/projects/{pid}/automatic/resume", headers=as_user("alice") | JSON)


async def pauses(app: FastAPI, pid: str) -> dict[str, Any]:
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        return (await feed.project_pauses(conn, "alice", settings=app.state.settings))[pid]
    finally:
        await conn.close()


async def held_answer(
    app: FastAPI, web: httpx.AsyncClient, fake: RoutedFake
) -> tuple[str, list[str], asyncio.Event]:
    """Planner asks Researcher; Researcher's automatic answer is running,
    held before its first frame."""
    pid, (planner, researcher) = await vault_garden(app, web, "Planner", "Researcher")
    hold = asyncio.Event()
    fake.route(ASKED, ["In 1999."], hold=hold)
    fake.route(ANSWERED, ["Thanks."])
    await ask(web, fake, planner, "#2", "What year was it?")
    await wait_until(lambda: (g := hub.get(researcher)) is not None and g.origin == "auto")
    assert [c.project_id for c in keyring.armed()] == [pid]
    return pid, [planner, researcher], hold


def no_locked_errors(caplog: pytest.LogCaptureFixture) -> None:
    assert not [
        r
        for r in caplog.records
        if "ProjectLocked" in r.getMessage()
        or (r.exc_info and r.exc_info[0] is keyring.ProjectLocked)
    ]


# --- sealed at rest --------------------------------------------------------------------


async def test_a_relayed_round_trip_is_sealed_at_rest_and_drops_its_key(
    running: App, fake_openai: RoutedFake, canary: str
) -> None:
    app, web = running
    pid, (planner, _) = await vault_garden(app, web, f"Planner {canary}", f"Researcher {canary}")
    fake_openai.route(ASKED, [f"In 1999, {canary}."])
    fake_openai.route(ANSWERED, [f"Thanks, {canary}."])
    asked = await ask(web, fake_openai, planner, "#2", f"What year, {canary}?", content=canary)
    await quiet(app)
    request, reply = await pieces(app)
    assert (request["id"], request["state"]) == (asked["id"], "answered")
    assert (reply["kind"], reply["state"]) == ("answer", "read")
    for row in await rows(app, "SELECT text, sender_title, recipient_title FROM mail"):
        assert all(crypto_sealed(value) for value in row if value is not None), row
    ((first_words, paused),) = await rows(app, "SELECT first_words, paused FROM mail_chains")
    assert crypto_sealed(first_words) and paused is None
    shown = await web.get(f"/api/mail/{reply['id']}", headers=as_user("alice"))
    assert shown.status_code == 200 and shown.json()["text"] == f"In 1999, {canary}."
    await wait_until(lambda: not keyring.armed())
    assert (await pauses(app, pid))["key_until"] is None
    assert_nowhere(app, canary)


# --- arming only while the unlock lives (C-1) ---------------------------------------------


async def test_a_lock_during_the_turn_leaves_its_chain_paused_key(
    running: App, fake_openai: RoutedFake
) -> None:
    app, web = running
    pid, (planner, _) = await vault_garden(app, web, "Planner", "Researcher")
    hold = asyncio.Event()
    fake_openai.route(
        "ask now",
        [{"tool_calls": [call("send_message", {"to": "#2", "text": "Q?", "wants_reply": True})]}],
        finish_reason="tool_calls",
    )
    fake_openai.route("ask now", ["asked"], hold=hold)
    fake_openai.route(ASKED, ["In 1999."])
    fake_openai.route(ANSWERED, ["Thanks."])
    sending = asyncio.create_task(
        web.post(
            f"/api/conversations/{planner}/messages",
            json={"content": "ask now"},
            headers=as_user("alice"),
        )
    )
    await wait_until(lambda: len(fake_openai.requests) >= 2)
    assert (await lock(web, pid)).status_code == 204
    hold.set()
    assert (await sending).status_code == 423  # stored, and no longer shown here
    await quiet(app)
    ((_, paused),) = await chain_rows(app)
    assert paused == "key" and keyring.armed() == []
    (request,) = await pieces(app)
    assert request["state"] == "queued"
    await unlock(web, pid)
    assert (await resume(web, pid)).json()["resumed"]
    await quiet(app)
    request, reply = await pieces(app)
    assert request["state"] == "answered" and reply["kind"] == "answer"


# --- what ends a chain key (C-4) ---------------------------------------------------------


async def test_a_lock_mid_delivery_puts_it_back_and_pauses_key(
    running: App, fake_openai: RoutedFake, caplog: pytest.LogCaptureFixture
) -> None:
    app, web = running
    pid, (_, researcher), hold = await held_answer(app, web, fake_openai)
    generation = hub.get(researcher)
    assert (await lock(web, pid)).status_code == 204
    assert keyring.armed() == []
    await wait_until(lambda: generation.done)
    assert generation.cancel_reason == "key"
    hold.set()
    await quiet(app)
    ((_, paused),) = await chain_rows(app)
    assert paused == "key"
    (request,) = await pieces(app)
    assert request["state"] == "queued"
    assert await rows(
        app, "SELECT count(*) FROM messages WHERE conversation_id = ?", researcher
    ) == [(0,)]
    no_locked_errors(caplog)
    await unlock(web, pid)
    fake_openai.route(ASKED, ["In 1999."])
    fake_openai.route(ANSWERED, ["Thanks."])
    await resume(web, pid)
    await quiet(app)
    request, reply = await pieces(app)
    assert request["state"] == "answered" and reply["kind"] == "answer"


async def test_a_password_change_ends_the_chain_key(running: App, fake_openai: RoutedFake) -> None:
    app, web = running
    pid, _, hold = await held_answer(app, web, fake_openai)
    changed = await web.put(
        f"/api/projects/{pid}/password",
        json={"old": PASSWORD, "new": "a brand new passphrase"},
        headers=as_user("alice"),
    )
    assert changed.status_code == 200, changed.text
    assert keyring.armed() == []
    hold.set()
    await quiet(app)
    ((_, paused),) = await chain_rows(app)
    assert paused == "key"


async def test_a_delete_ends_the_chain_key(running: App, fake_openai: RoutedFake) -> None:
    app, web = running
    pid, _, hold = await held_answer(app, web, fake_openai)
    deleted = await web.delete(f"/api/projects/{pid}", headers=as_user("alice") | JSON)
    assert deleted.status_code in (200, 204), deleted.text
    assert keyring.armed() == []
    hold.set()
    await quiet(app)


async def nested(
    app: FastAPI, web: httpx.AsyncClient, fake: RoutedFake
) -> tuple[str, list[str], asyncio.Event, asyncio.Event]:
    """Planner asks Researcher, whose automatic reply asks Critic; each of
    the two automatic replies held before its first frame."""
    pid, chats = await vault_garden(app, web, "Planner", "Researcher", "Critic")
    first, second = asyncio.Event(), asyncio.Event()
    check = call("send_message", {"to": "#3", "text": "Check?", "wants_reply": True}, call_id="n1")
    fake.route(
        "Answer Planner's request",
        [{"tool_calls": [check]}],
        finish_reason="tool_calls",
        hold=first,
    )
    fake.route("Answer Planner's request", ["Asked Critic."])
    fake.route("Answer Researcher's request", ["Fine."], hold=second)
    fake.route("with what has arrived above", ["Yes."])
    fake.route(ANSWERED, ["Great."])
    await ask(web, fake, chats[0], "#2", "Is it fine?")
    await wait_until(lambda: (g := hub.get(chats[1])) is not None and g.origin == "auto")
    return pid, chats, first, second


async def test_an_automatic_hop_never_moves_the_deadline(
    running: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, web = running
    monkeypatch.setattr(keyring, "arm_chain", functools.partial(keyring.arm_chain, seconds=1.5))
    pid, (_, _, critic), first, second = await nested(app, web, fake_openai)
    (armed,) = keyring.armed()
    deadline, until = armed.deadline, (await pauses(app, pid))["key_until"]
    first.set()
    await wait_until(lambda: (g := hub.get(critic)) is not None and g.origin == "auto")
    (still,) = keyring.armed()
    assert (still.deadline, (await pauses(app, pid))["key_until"]) == (deadline, until)
    generation = hub.get(critic)
    await wait_until(lambda: generation.done, timeout=5)
    assert generation.cancel_reason == "key"
    second.set()
    await quiet(app)
    assert (await chain_rows(app))[0][1] == "key"


async def test_an_automatic_hop_after_the_unlock_ended_runs_on(
    running: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, web = running
    _, _, first, second = await nested(app, web, fake_openai)
    monkeypatch.setattr(keyring.keyring, "session_alive", lambda origin: False)
    first.set()
    second.set()
    await quiet(app)
    assert (await chain_rows(app))[0][1] is None
    requests = [p["state"] for p in await pieces(app) if p["kind"] == "request"]
    assert requests == ["answered", "answered"]
    assert keyring.armed() == []


async def test_a_landing_that_fails_after_arming_drops_the_key(
    running: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, web = running
    _, (planner, _) = await vault_garden(app, web, "Planner", "Researcher")
    real_arm, real_now = turnrun.arm_chain, turnrun._now
    armed: list[bool] = []

    async def arm(*args: Any) -> bool:
        armed.append(await real_arm(*args))
        return armed[-1]

    def now() -> str:
        if armed:
            raise RuntimeError("commit lost")
        return real_now()

    monkeypatch.setattr(turnrun, "arm_chain", arm)
    monkeypatch.setattr(turnrun, "_now", now)
    step(fake_openai, call("send_message", {"to": "#2", "text": "Q?", "wants_reply": True}))
    answer(fake_openai, "asked")
    with pytest.raises(RuntimeError, match="commit lost"):
        await send(web, planner, "ask them")
    await quiet(app)
    assert armed == [True]
    assert keyring.armed() == []
    assert [p["state"] for p in await pieces(app)] == ["withdrawn"]


async def test_the_deadline_pauses_key_and_resume_arms_again(
    running: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, web = running
    monkeypatch.setattr(keyring, "arm_chain", functools.partial(keyring.arm_chain, seconds=0.3))
    pid, (_, researcher), hold = await held_answer(app, web, fake_openai)
    assert (await pauses(app, pid))["key_until"] is not None
    generation = hub.get(researcher)
    await wait_until(lambda: generation.done)
    assert generation.cancel_reason == "key"
    await wait_until(lambda: not keyring.armed())
    hold.set()
    await quiet(app)
    assert (await chain_rows(app))[0][1] == "key"
    monkeypatch.undo()
    fake_openai.route(ASKED, ["In 1999."])
    fake_openai.route(ANSWERED, ["Thanks."])
    assert (await resume(web, pid)).json()["resumed"]
    await quiet(app)
    request, reply = await pieces(app)
    assert request["state"] == "answered" and reply["kind"] == "answer"


# --- never reachable without the cookie (C-3) --------------------------------------------


async def test_an_armed_chain_opens_nothing_to_a_request_without_the_cookie(
    running: App, fake_openai: RoutedFake
) -> None:
    app, web = running
    pid, (planner, researcher), hold = await held_answer(app, web, fake_openai)
    import traceback

    orig = keyring.ProjectLocked.__init__

    def init(self, *a, **kw):
        traceback.print_stack(limit=12)
        orig(self, *a, **kw)

    keyring.ProjectLocked.__init__ = init
    async with await https_client(app) as bare:
        for path in (
            f"/api/conversations/{researcher}",
            f"/api/conversations/{researcher}/stream",
            f"/api/projects/{pid}/mail?view=waiting",
            f"/api/conversations/{planner}/mail-summary",
        ):
            answer = await bare.get(path, headers=as_user("alice"))
            assert answer.status_code == 423, (path, answer.status_code)
    hold.set()
    await quiet(app)


async def test_vault_mail_by_id_is_423_when_locked(running: App, fake_openai: RoutedFake) -> None:
    app, web = running
    pid, (planner, _) = await vault_garden(app, web, "Planner", "Researcher")
    fake_openai.route(ASKED, ["In 1999."])
    fake_openai.route(ANSWERED, ["Thanks."])
    asked = await ask(web, fake_openai, planner, "#2", "What year was it?")
    await quiet(app)
    assert (await lock(web, pid)).status_code == 204
    shown = await web.get(f"/api/mail/{asked['id']}", headers=as_user("alice"))
    assert shown.status_code == 423
    dismissed = await web.post(f"/api/mail/{asked['id']}/dismiss", headers=as_user("alice") | JSON)
    assert dismissed.status_code == 423


# --- the rest of the mail, sealed ------------------------------------------------------


@pytest.fixture
def leases(monkeypatch: pytest.MonkeyPatch) -> list[keyring.Lease]:
    """Every lease taken from a cookie during the test."""
    taken: list[keyring.Lease] = []
    real = keyring.keyring.lease

    def recording(*args: Any, **kwargs: Any) -> keyring.Lease | None:
        found = real(*args, **kwargs)
        if found is not None:
            taken.append(found)
        return found

    monkeypatch.setattr(keyring.keyring, "lease", recording)
    return taken


async def test_notes_notices_fork_copies_and_list_chats_are_sealed(
    running: App, fake_openai: RoutedFake, canary: str, leases: list[keyring.Lease]
) -> None:
    app, web = running
    pid, (planner, researcher) = await vault_garden(
        app, web, f"Planner {canary}", f"Researcher {canary}"
    )
    fake_openai.route(ASKED, [f"In 1999, {canary}."])
    fake_openai.route(ANSWERED, ["Thanks."])
    await ask(web, fake_openai, planner, "#2", f"What year, {canary}?")
    await quiet(app)
    step(fake_openai, call("list_chats", {}, call_id="l1"))
    answer(fake_openai, "listed")
    listed = await send(web, planner, "who is there")
    assert listed.status_code == 201, listed.text
    (tool,) = [m for m in listed.json()["step_messages"] if m["role"] == "tool"]
    assert f"Researcher {canary}" in tool["content"]
    await web.post(f"/api/projects/{pid}/automatic/stop", headers=as_user("alice") | JSON)
    await pass_note(web, fake_openai, planner, "#2", f"A note, {canary}.")
    asked = await ask(web, fake_openai, researcher, "#1", f"Another, {canary}?")
    dismissed = await web.post(f"/api/mail/{asked['id']}/dismiss", headers=as_user("alice") | JSON)
    assert dismissed.status_code == 200, dismissed.text
    kinds = {kind for (kind,) in await rows(app, "SELECT kind FROM mail")}
    assert {"note", "request", "answer", "notice"} <= kinds
    ((last,),) = await rows(
        app,
        "SELECT id FROM messages WHERE conversation_id = ? AND role = 'assistant'"
        " ORDER BY created_at DESC, rowid DESC LIMIT 1",
        planner,
    )
    forked = await web.post(
        f"/api/conversations/{planner}/fork",
        json={"at_message_id": last, "endpoint_id": "ep-1", "model": "test-model"},
        headers=as_user("alice"),
    )
    assert forked.status_code == 201, forked.text
    copies = await rows(app, "SELECT text, sender_title, recipient_title FROM mail_copies")
    assert copies
    for row in [*copies, *await rows(app, "SELECT text, sender_title, recipient_title FROM mail")]:
        assert all(crypto_sealed(value) for value in row if value), row
    for (words,) in await rows(app, "SELECT first_words FROM mail_chains"):
        assert crypto_sealed(words)
    assert_nowhere(app, canary)
    assert (await lock(web, pid)).status_code == 204
    await wait_until(lambda: not keyring.armed())
    assert leases and not [lease for lease in leases if lease.live]


async def test_a_chain_waiting_on_the_person_drops_its_key(
    running: App, fake_openai: RoutedFake
) -> None:
    app, web = running
    pid, (_, researcher), hold = await held_answer(app, web, fake_openai)
    fake_openai.route(FAILED, ["They couldn't answer."])
    running_now = hub.get(researcher)
    stopped = await web.post(
        f"/api/conversations/{researcher}/cancel",
        json={"generation_id": running_now.id},
        headers=as_user("alice"),
    )
    assert stopped.status_code in (200, 202, 204), stopped.text
    hold.set()
    await quiet(app)
    await wait_until(lambda: not keyring.armed())
    ((_, paused),) = await chain_rows(app)
    assert paused is None
    ((hold_reason,),) = await rows(app, "SELECT hold FROM mail WHERE kind = 'request'")
    assert hold_reason == "failed:stopped"
    assert (await pauses(app, pid))["key_until"] is None


async def test_a_key_pause_reaches_the_feed_without_its_words(
    running: App, fake_openai: RoutedFake
) -> None:
    app, web = running
    pid, _, hold = await held_answer(app, web, fake_openai)
    assert (await lock(web, pid)).status_code == 204
    hold.set()
    await quiet(app)
    shown = await pauses(app, pid)
    assert shown["key_until"] is None
    (entry,) = shown["paused"]
    assert entry["reason"] == "key" and entry["first_words"] is None


# --- proposals through a relayed chat ----------------------------------------------------


async def test_a_relayed_reply_proposes_and_applies_sealed(
    running: App, fake_openai: RoutedFake, canary: str
) -> None:
    app, web = running
    _, (planner, researcher) = await vault_garden(app, web, "Planner", "Researcher")
    write = call("write_file", {"path": "answer.md", "content": f"{canary}\n"}, call_id="w")
    fake_openai.route(ASKED, [{"tool_calls": [write]}], finish_reason="tool_calls")
    fake_openai.route(ASKED, ["Proposed."])
    fake_openai.route(ANSWERED, ["Thanks."])
    await ask(web, fake_openai, planner, "#2", "Write it down?")
    await quiet(app)
    ((proposal_id,),) = await rows(app, "SELECT message_id FROM file_proposals")
    shown = await web.get(
        f"/api/conversations/{researcher}/proposals/{proposal_id}", headers=as_user("alice")
    )
    assert shown.status_code == 200, shown.text
    assert canary in str(shown.json()["proposed"])
    applied = await web.post(
        f"/api/conversations/{researcher}/proposals/{proposal_id}/apply",
        json={},
        headers=as_user("alice"),
    )
    assert applied.status_code == 200, applied.text
    ((name, sha),) = await rows(
        app,
        "SELECT e.name, b.sha256 FROM project_entries e"
        " JOIN project_file_versions v ON v.entry_id = e.id"
        " JOIN file_blobs b ON b.id = v.blob_id WHERE e.kind = 'file'",
    )
    assert crypto_sealed(name) and sha.startswith("\x01")
    assert_nowhere(app, canary)


# --- who may encrypt ---------------------------------------------------------------------


async def test_may_encrypt_needs_may_create_projects_too(running: App) -> None:
    app, _ = running
    await allow(app, everyone=True)
    conn = await connect(db_path(app.state.settings.data_dir))
    try:
        for creates, expected in ((True, True), (False, False)):
            who = Identity("carol", "carol", is_admin=False, may_create_projects=creates)
            assert await encryption.may_encrypt(conn, who) is expected
    finally:
        await conn.close()


async def test_a_locked_project_s_chats_delete_with_their_mail(
    running: App, fake_openai: RoutedFake
) -> None:
    app, web = running
    pid, chats = await vault_garden(app, web, "Planner", "Researcher", "Critic")
    planner, researcher, _ = chats
    hold = asyncio.Event()
    fake_openai.route(ASKED, ["In 1999."], hold=hold)
    await ask(web, fake_openai, planner, "#2", "What year was it?")
    await wait_until(lambda: (g := hub.get(researcher)) is not None and g.origin == "auto")
    await lock(web, pid)
    hold.set()
    await quiet(app)
    assert [p["state"] for p in await pieces(app)] == ["queued"]
    async with await https_client(app) as bare:
        for chat in chats:
            gone = await bare.delete(f"/api/conversations/{chat}", headers=as_user("alice") | JSON)
            assert gone.status_code == 204, gone.text
    assert [p["state"] for p in await pieces(app)] == ["withdrawn"]


@pytest.mark.parametrize("locked", [True, False])
async def test_a_chat_answering_automatically_deletes_without_the_key(
    running: App, fake_openai: RoutedFake, locked: bool
) -> None:
    app, web = running
    pid, (planner, researcher), hold = await held_answer(app, web, fake_openai)
    if locked:
        await lock(web, pid)
    async with await https_client(app) as bare:
        gone = await bare.delete(
            f"/api/conversations/{researcher}", headers=as_user("alice") | JSON
        )
    assert gone.status_code == 204, gone.text
    hold.set()
    await quiet(app)
    (notice,) = await rows(
        app, "SELECT sender_title, recipient_title FROM mail WHERE kind = 'notice'"
    )
    assert all(crypto_sealed(title) for title in notice)
    if locked:
        await unlock(web, pid)
    shown = await web.get(f"/api/projects/{pid}/mail?view=waiting", headers=as_user("alice"))
    assert shown.status_code == 200, shown.text
    assert "Researcher" in shown.text and "Planner" in shown.text
    assert planner


async def test_a_keyed_notice_snapshots_the_asker_title_sanitized(
    running: App, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, web = running
    raw = '"Plan"  [A] `b`  ' + "x" * 40
    _, (planner, researcher) = await vault_garden(app, web, raw, "Researcher")
    hold = asyncio.Event()
    fake_openai.route(ASKED, ["In 1999."], hold=hold)
    await ask(web, fake_openai, planner, "#2", "What year was it?")
    await wait_until(lambda: (g := hub.get(researcher)) is not None and g.origin == "auto")
    stored: list[Any] = []
    real = mail._insert

    async def insert(conn: Any, **columns: Any) -> Any:
        if columns["kind"] == mail.NOTICE:
            stored.append(columns["recipient_title"])
        return await real(conn, **columns)

    monkeypatch.setattr(mail, "_insert", insert)
    gone = await web.delete(f"/api/conversations/{researcher}", headers=as_user("alice") | JSON)
    assert gone.status_code == 204, gone.text
    hold.set()
    await quiet(app)
    assert stored == [mail.sanitize_title(raw)] and stored[0] != raw
    (sealed,) = await rows(app, "SELECT recipient_title FROM mail WHERE kind = 'notice'")
    assert crypto_sealed(sealed[0])


def test_the_wire_sanitizes_a_snapshot_title_on_read() -> None:
    raw = '"Plan"  [A] `b`  ' + "x" * 80
    piece = dataclasses.replace(
        mail.unsent_note(sender_number=1, sender_title="A", text="t"), recipient_title=raw
    )
    assert mail.wire(piece)["to"]["title"] == mail.sanitize_title(raw)
    assert mail.wire(dataclasses.replace(piece, recipient_title=""))["to"]["title"] == ""


# --- Resume, and questions waiting behind one another -----------------------------------


@pytest.mark.parametrize("stop_first", [True, False])
async def test_one_resume_after_a_stop_is_enough(
    running: App, fake_openai: RoutedFake, stop_first: bool
) -> None:
    app, web = running
    pid, (planner, _, critic) = await vault_garden(app, web, "Planner", "Researcher", "Critic")
    # Critic is busy with its person's own message: the question waits.
    hold = asyncio.Event()
    fake_openai.route("a long one", ["mine"], hold=hold)
    mine = asyncio.create_task(
        web.post(
            f"/api/conversations/{critic}/messages",
            json={"content": "a long one"},
            headers=as_user("alice"),
        )
    )
    await wait_until(lambda: hub.get(critic) is not None)
    fake_openai.route(ASKED, ["In 1999."])
    fake_openai.route(ANSWERED, ["Thanks."])
    await ask(web, fake_openai, planner, "#3", "What year was it?")
    if stop_first:
        stopped = await web.post(
            f"/api/projects/{pid}/automatic/stop", headers=as_user("alice") | JSON
        )
        assert stopped.status_code == 200, stopped.text
        app.state.scheduler.wake()
        await wait_until(lambda: not keyring.armed())
        assert (await resume(web, pid)).status_code == 200
        assert len(keyring.armed()) == 1
    hold.set()
    assert (await mine).status_code == 201
    await wait_until(lambda: not keyring.armed(), timeout=10)
    await quiet(app)
    assert [paused for _, paused in await chain_rows(app)] == [None]
    assert ("request", "answered") in [(p["kind"], p["state"]) for p in await pieces(app)]


async def test_three_questions_waiting_for_one_chat_are_all_answered(
    running: App, fake_openai: RoutedFake
) -> None:
    app, web = running
    _, (critic, *askers) = await vault_garden(app, web, "Critic", "Ann", "Ben", "Cid")
    hold = asyncio.Event()
    fake_openai.route("a long one", ["mine"], hold=hold)
    mine = asyncio.create_task(
        web.post(
            f"/api/conversations/{critic}/messages",
            json={"content": "a long one"},
            headers=as_user("alice"),
        )
    )
    await wait_until(lambda: hub.get(critic) is not None)
    for asker in askers:
        fake_openai.route(ASKED, ["In 1999."])
        fake_openai.route(ANSWERED, ["Thanks."])
        await ask(web, fake_openai, asker, "#1", "What year was it?")
    app.state.scheduler.wake()
    await asyncio.sleep(0.1)
    assert len(keyring.armed()) == 3
    hold.set()
    assert (await mine).status_code == 201
    await wait_until(lambda: not keyring.armed(), timeout=15)
    await quiet(app)
    assert [paused for _, paused in await chain_rows(app)] == [None] * 3
    assert [p["state"] for p in await pieces(app) if p["kind"] == "request"] == ["answered"] * 3


@pytest.mark.parametrize("reason", ["budget", "changes"])
async def test_resume_leaves_a_run_at_its_limit_to_its_own_button(
    running: App, fake_openai: RoutedFake, reason: str
) -> None:
    app, web = running
    pid, _, hold = await held_answer(app, web, fake_openai)
    ((chain, _),) = await chain_rows(app)
    await execute(app, "UPDATE projects SET auto_paused = 'stopped'")
    await execute(app, f"UPDATE mail_chains SET paused = '{reason}'")
    for found in list(keyring.armed()):
        keyring.drop_chain(found.chain_id)
    response = await resume(web, pid)
    assert response.json()["resumed"] == []
    assert await chain_rows(app) == [(chain, reason)]
    assert keyring.armed() == []
    hold.set()
    await quiet(app)
