"""Hub-level Cancel through the HTTP surface (M1.5, reversing no-Stop).

Same interaction model as test_streaming_routes: ASGITransport buffers
responses, so an in-flight generation is held open by gating the FAKE
UPSTREAM (GatedFake) while the send runs as an asyncio task; the cancel POST
then provably races a live, parked generation. The hub-level contract itself
(barrier timing, double cancel, shutdown vs user cancel) is test_streamhub's;
this suite pins the route: status codes, ownership scoping, rollback-to-draft
plus the distinct ``cancelled`` terminal event, and the buffered
``stream=false`` settlement.
"""

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import as_user, seed_model
from fastapi import FastAPI
from test_streaming_routes import (
    WAIT_TIMEOUT_S,
    GatedFake,
    get_detail,
    send,
    sse_events,
    start_conversation,
    wait_for,
    wait_upstream_completion_called,
)

from bungalow import turnrun
from bungalow.db import connect
from bungalow.routes import conversations as conversations_module
from bungalow.streamhub import hub


@pytest.fixture
def fake_openai() -> GatedFake:
    return GatedFake(models=["test-model"])


async def cancel(
    client: httpx.AsyncClient, conversation_id: str, uid: str = "alice"
) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{conversation_id}/cancel",
        json={},
        headers=as_user(uid),
    )


async def first_delta_buffered(conversation_id: str) -> None:
    """Wait until the generation has relayed at least one delta — provably
    mid-stream, parked on the gated upstream."""

    async def buffered() -> bool:
        generation = hub.get(conversation_id)
        return generation is not None and len(generation.events) >= 1

    await wait_for(buffered)


# --- happy path ---------------------------------------------------------------


async def test_cancel_mid_stream_rolls_back_and_emits_cancelled(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """Cancel while parked mid-stream: 200 {cancelled}, the partial and the
    user message vanish (rollback precision pinned by a prior exchange), the
    content returns as the server-synced draft, and subscribers get the
    distinct ``cancelled`` terminal event — never an ``error``."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.script_stream(["fine"])
    response = await send(client, conversation_id, "turn one", stream=True)
    assert sse_events(response.text)[-1]["type"] == "done"

    fake_openai.gate_after = 2  # role + "Hel" flow; parked before "lo"
    fake_openai.script_stream(["Hel", "lo"])
    task = asyncio.create_task(send(client, conversation_id, "doomed", stream=True))
    try:
        await first_delta_buffered(conversation_id)
        response = await cancel(client, conversation_id)
        assert response.status_code == 200
        assert response.json() == {"cancelled": True}

        # A second cancel has nothing left to initiate — 409 either way the
        # race lands (still being cancelled, or already gone).
        response = await cancel(client, conversation_id)
        assert response.status_code == 409
    finally:
        fake_openai.gate.set()

    events = sse_events((await task).text)
    assert [e["type"] for e in events] == ["content", "cancelled"]
    assert events[-1] == {"type": "cancelled", "draft": "doomed", "steps": 0}

    detail = await get_detail(client, conversation_id)
    assert [m["content"] for m in detail["messages"]] == ["turn one", "fine"]
    assert detail["draft"] == "doomed"
    assert detail["generating"] is False
    assert "generating_since" not in detail


async def test_cancel_settles_the_buffered_nonstream_response(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """Cancelling a stream=false send (presentation-only: the engine call is
    streamed and cancellable all the same) settles the awaiting POST as
    200 {cancelled, draft} — never a 5xx, never the done shape."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.gate_after = 1  # role flows; parked before the delta
    fake_openai.script_stream(["never lands"])

    task = asyncio.create_task(send(client, conversation_id, "buffered", stream=False))
    try:
        await wait_upstream_completion_called(fake_openai)
        assert (await get_detail(client, conversation_id))["generating"] is True
        response = await cancel(client, conversation_id)
        assert response.status_code == 200
    finally:
        fake_openai.gate.set()

    response = await task
    assert response.status_code == 200
    assert response.json() == {"cancelled": True, "draft": "buffered", "steps": 0}

    detail = await get_detail(client, conversation_id)
    assert detail["messages"] == []
    assert detail["draft"] == "buffered"
    assert detail["generating"] is False


async def test_cancel_rollback_merges_concurrent_draft(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """A draft another device saved mid-generation survives the rollback: the
    rolled-back message is PREPENDED to it (mirroring the client-side merge) —
    never overwriting the strictly newer text. The send committed draft=NULL,
    so a non-NULL stored draft proves the concurrent save."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.gate_after = 2
    fake_openai.script_stream(["Hel", "lo"])

    task = asyncio.create_task(send(client, conversation_id, "message M", stream=True))
    try:
        await first_delta_buffered(conversation_id)
        # The other device autosaves new typing while the generation runs.
        response = await client.put(
            f"/api/conversations/{conversation_id}/draft",
            json={"draft": "newer draft D"},
            headers=as_user("alice"),
        )
        assert response.status_code == 200
        response = await cancel(client, conversation_id)
        assert response.status_code == 200
    finally:
        fake_openai.gate.set()

    assert sse_events((await task).text)[-1]["type"] == "cancelled"
    detail = await get_detail(client, conversation_id)
    assert detail["messages"] == []
    assert detail["draft"] == "message M\nnewer draft D"


# --- cancel racing an outcome that is already settling ------------------------


class _ParkedRollbackConn:
    """Delegates to a real aiosqlite connection but PARKS rollback() until
    released — holds the generation task inside rollback_to_draft's awaits,
    the exact suspension the settlement barrier must protect."""

    def __init__(self, conn: Any, entered: asyncio.Event, release: asyncio.Event) -> None:
        self._conn = conn
        self._entered = entered
        self._release = release

    async def rollback(self) -> None:
        self._entered.set()
        await self._release.wait()
        await self._conn.rollback()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


async def test_cancel_racing_error_rollback_is_refused_and_error_lands(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """THE settlement race: upstream dies mid-stream (exactly when users reach
    for Cancel) and the cancel POST lands while the task is inside
    rollback_to_draft. It must get 409 — the outcome is settling — and the
    error terminal + rollback must land intact. Pre-fix, the CancelledError
    escaped the handler: 200 {cancelled}, NO terminal event at all, the user
    message stranded in the DB, the draft write-back lost."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    entered, release = asyncio.Event(), asyncio.Event()

    async def parked_connect(path: Path) -> _ParkedRollbackConn:
        return _ParkedRollbackConn(await connect(path), entered, release)

    monkeypatch.setattr("bungalow.turnrun.connect", parked_connect)
    fake_openai.script_stream(["par", "tial"], disconnect_after=2)

    task = asyncio.create_task(send(client, conversation_id, "doomed", stream=True))
    try:
        await asyncio.wait_for(entered.wait(), timeout=WAIT_TIMEOUT_S)
        response = await cancel(client, conversation_id)
        assert response.status_code == 409
        assert response.json()["detail"] == {"error": "nothing_to_cancel"}
    finally:
        release.set()

    events = sse_events((await task).text)
    assert [e["type"] for e in events] == ["content", "error"]  # exactly one terminal
    assert events[-1]["draft"] == "doomed"
    detail = await get_detail(client, conversation_id)
    assert detail["messages"] == []  # the user message rolled back
    assert detail["draft"] == "doomed"
    assert detail["generating"] is False

    # Control: the parked-connection plumbing alone (release pre-set, no
    # cancel) behaves exactly like a plain mid-stream failure.
    entered.clear()
    fake_openai.script_stream(["x"], disconnect_after=1)
    # As the client sends: no save of the new text first, the last-saved
    # draft named (the returned "doomed").
    response = await send(
        client, conversation_id, "control", stream=True, draft_seen="doomed"
    )
    assert sse_events(response.text)[-1]["type"] == "error"
    detail = await get_detail(client, conversation_id)
    assert detail["messages"] == []
    assert detail["draft"] == "control"


async def test_cancel_while_connecting_still_emits_cancelled(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancel landing before the task's own DB connection even opens must
    still end the stream with the cancelled terminal — nothing is persisted
    yet, so there is nothing to roll back; the text still returns as the draft (M8.9).
    Pre-fix, connect() sat outside the try and the stream closed event-less."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    entered, release = asyncio.Event(), asyncio.Event()

    async def parked_connect(path: Path) -> Any:
        entered.set()
        await release.wait()
        return await connect(path)

    monkeypatch.setattr("bungalow.turnrun.connect", parked_connect)
    task = asyncio.create_task(send(client, conversation_id, "early", stream=True))
    try:
        await asyncio.wait_for(entered.wait(), timeout=WAIT_TIMEOUT_S)
        response = await cancel(client, conversation_id)
        assert response.status_code == 200
        assert response.json() == {"cancelled": True}
    finally:
        release.set()

    assert sse_events((await task).text) == [{"type": "cancelled", "draft": "early", "steps": 0}]
    detail = await get_detail(client, conversation_id)
    assert detail["messages"] == []
    # M8.9: the draft is written even when nothing was persisted — a send can
    # wait at the gate for a while before it connects, and a cancel there must
    # still hand the text back on every device.
    assert detail["draft"] == "early"
    assert detail["generating"] is False


# --- nothing to cancel --------------------------------------------------------


async def test_cancel_with_nothing_in_flight_is_409(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    conversation_id = await start_conversation(client)
    response = await cancel(client, conversation_id)
    assert response.status_code == 409
    assert response.json()["detail"] == {"error": "nothing_to_cancel"}

    # A finished generation is equally uncancellable.
    fake_openai.script_stream(["done deal"])
    response = await send(client, conversation_id, "quick", stream=True)
    assert sse_events(response.text)[-1]["type"] == "done"
    response = await cancel(client, conversation_id)
    assert response.status_code == 409
    detail = await get_detail(client, conversation_id)
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]


async def test_cancel_after_persist_begun_is_409_and_reply_survives(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """Cancel-after-persist is a no-op by contract. The fake is gated right at
    done (everything but [DONE] has flowed); the barrier flag is set on the
    live generation at that parked point — the route crosses it the moment
    [DONE] arrives, and the flag is what hub.cancel refuses on (its live
    timing is pinned in test_streamhub) — so the 409 provably hits an ACTIVE
    persisting generation and tears nothing down."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.gate_after = 3  # role, "reply", finish flow; parked before [DONE]
    fake_openai.script_stream(["reply"])

    task = asyncio.create_task(send(client, conversation_id, "keep me", stream=True))
    try:
        await first_delta_buffered(conversation_id)
        generation = hub.get(conversation_id)
        assert generation is not None and not generation.done
        generation.begin_persist()

        response = await cancel(client, conversation_id)
        assert response.status_code == 409
        assert response.json()["detail"] == {"error": "nothing_to_cancel"}
        assert generation.cancelled is False  # the refusal never marked it
    finally:
        fake_openai.gate.set()

    events = sse_events((await task).text)
    assert [e["type"] for e in events] == ["content", "done"]
    detail = await get_detail(client, conversation_id)
    assert [m["content"] for m in detail["messages"]] == ["keep me", "reply"]
    assert detail["draft"] is None


# --- isolation ----------------------------------------------------------------


async def test_cancel_is_owner_scoped(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """A foreign cancel is indistinguishable from a missing conversation
    (404, never 403/409) and leaves the generation running."""
    await seed_model(app)
    conversation_id = await start_conversation(client, uid="alice")
    fake_openai.gate_after = 2
    fake_openai.script_stream(["mine"])

    task = asyncio.create_task(send(client, conversation_id, "private", stream=True))
    try:
        await first_delta_buffered(conversation_id)
        response = await cancel(client, conversation_id, uid="bob")
        assert response.status_code == 404
        response = await cancel(client, "no-such-conversation", uid="alice")
        assert response.status_code == 404
        # Bob's attempt neither cancelled nor marked anything.
        generation = hub.get(conversation_id)
        assert generation is not None and not generation.cancelled
        assert (await get_detail(client, conversation_id))["generating"] is True
    finally:
        fake_openai.gate.set()

    assert sse_events((await task).text)[-1]["type"] == "done"
    detail = await get_detail(client, conversation_id)
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]


class ParkedProbe:
    """Holds the send's availability probe — the pre-flight window before
    the generation registers — until ``release`` is set."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        real = conversations_module.check_availability

        async def parked(*args: Any, **kwargs: Any) -> Any:
            self.entered.set()
            await self.release.wait()
            return await real(*args, **kwargs)

        # The send's probe is its pre-flight's (turnrun), a compaction's the route's.
        monkeypatch.setattr(conversations_module, "check_availability", parked)
        monkeypatch.setattr(turnrun, "check_availability", parked)


@pytest.mark.parametrize("stream", [False, True])
async def test_stop_during_the_preflight_answers_cancelled_and_starts_nothing(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    """Before ``hub.start`` there is no generation to cancel; the stop marks
    the pre-flight, and the send answers cancelled instead of starting — no
    upstream call, nothing persisted, the message back in the draft."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    probe = ParkedProbe(monkeypatch)
    task = asyncio.create_task(send(client, conversation_id, "too soon", stream=stream))
    try:
        await asyncio.wait_for(probe.entered.wait(), WAIT_TIMEOUT_S)
        response = await cancel(client, conversation_id)
        assert response.status_code == 200
        assert response.json() == {"cancelled": True}
    finally:
        probe.release.set()
    response = await task
    if stream:
        assert sse_events(response.text) == [{"type": "cancelled", "draft": "too soon"}]
    else:
        assert response.status_code == 200
        assert response.json() == {"cancelled": True, "draft": "too soon"}
    detail = await get_detail(client, conversation_id)
    assert detail["messages"] == []
    assert detail["draft"] == "too soon"
    assert detail["generating"] is False
    assert not any(r.url.path == "/v1/chat/completions" for r in fake_openai.requests)
    assert hub._preflights == {}


async def test_a_failed_preflight_leaves_no_mark_for_a_later_cancel(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app)
    conversation_id = await start_conversation(client)

    async def unavailable(*args: Any, **kwargs: Any) -> Any:
        return False, "unreachable", None, None

    monkeypatch.setattr(turnrun, "check_availability", unavailable)
    response = await send(client, conversation_id, "nobody home")
    assert response.status_code == 409
    assert hub._preflights == {}
    response = await cancel(client, conversation_id)
    assert response.status_code == 409
    assert response.json()["detail"] == {"error": "nothing_to_cancel"}


async def test_a_preflight_stop_answers_the_sent_text_not_the_stale_autosave(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored draft is still the composer's pre-send autosave (debounced,
    so usually a prefix of what was sent); the answer must not append it."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    response = await client.put(
        f"/api/conversations/{conversation_id}/draft",
        json={"draft": "too so"},
        headers=as_user("alice"),
    )
    assert response.status_code == 200
    probe = ParkedProbe(monkeypatch)
    task = asyncio.create_task(send(client, conversation_id, "too soon", stream=False))
    try:
        await asyncio.wait_for(probe.entered.wait(), WAIT_TIMEOUT_S)
        assert (await cancel(client, conversation_id)).status_code == 200
    finally:
        probe.release.set()
    response = await task
    assert response.json() == {"cancelled": True, "draft": "too soon"}
    assert (await get_detail(client, conversation_id))["draft"] == "too soon"


async def test_a_stop_at_a_settling_reply_never_reaches_another_devices_preflight(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
) -> None:
    await seed_model(app)
    conversation_id = await start_conversation(client)
    parked = asyncio.Event()

    async def landing(generation: Any) -> None:
        generation.begin_persist()
        await parked.wait()

    generation = hub.start(conversation_id, landing)
    other_device = hub.begin_preflight(conversation_id)
    try:
        await asyncio.sleep(0)
        response = await cancel(client, conversation_id)
        assert response.status_code == 409
        assert not other_device.is_set()
    finally:
        hub.end_preflight(conversation_id, other_device)
        parked.set()
        await asyncio.wait_for(generation._task, WAIT_TIMEOUT_S)


async def test_return_to_draft_merges_only_after_a_persisted_row(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """A persisted send cleared the draft, so a stored draft is newer and is
    kept below the text; an unpersisted one never cleared it, so a stored
    prefix of the text is its own stale autosave and is overwritten, while a
    different draft is still merged."""
    from bungalow.db import db_path

    await seed_model(app)
    conversation_id = await start_conversation(client)
    db = await connect(db_path(app.state.settings.data_dir))
    try:

        async def stored(draft: str | None) -> None:
            await db.execute(
                "UPDATE conversations SET draft = ? WHERE id = ?", (draft, conversation_id)
            )
            await db.commit()

        async def draft() -> str | None:
            cursor = await db.execute(
                "SELECT draft FROM conversations WHERE id = ?", (conversation_id,)
            )
            return (await cursor.fetchone())["draft"]

        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at)"
            " VALUES ('m-kept', ?, 'user', 'sent text', 't')",
            (conversation_id,),
        )
        await stored("typed on another device")
        returned = await turnrun._return_to_draft(db, conversation_id, "m-kept", "sent text")
        assert await draft() == "sent text\ntyped on another device"
        assert returned.draft == await draft()

        await stored("sent te")
        await turnrun._return_to_draft(db, conversation_id, "m-never", "sent text")
        assert await draft() == "sent text"

        await stored("sent te")
        await turnrun._return_to_draft(db, conversation_id, None, "sent text")
        assert await draft() == "sent text"

        await stored("  sent text \n")
        await turnrun._return_to_draft(db, conversation_id, None, "sent text")
        assert await draft() == "sent text"

        await stored("typed on another device")  # not this send's autosave: never lost
        await turnrun._return_to_draft(db, conversation_id, None, "sent text")
        assert await draft() == "sent text\ntyped on another device"

        await stored("left alone")
        returned = await turnrun._return_to_draft(db, conversation_id, None, "")
        assert await draft() == "left alone"
        assert returned.draft == "left alone"
    finally:
        await db.close()


# --- the terminal's draft is the one stored -----------------------------------

OTHER_TAB = "going on…"


async def other_tab_saves(client: httpx.AsyncClient, conversation_id: str) -> None:
    response = await client.put(
        f"/api/conversations/{conversation_id}/draft",
        json={"draft": OTHER_TAB},
        headers=as_user("alice"),
    )
    assert response.status_code == 200


@pytest.mark.parametrize("stream", [True, False])
async def test_a_stop_returns_the_merged_draft_another_tab_typed_under(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake, stream: bool
) -> None:
    """Tab B types and autosaves; tab A sends "go" and stops it. The rollback
    stores "go" above B's text, and the terminal says so — never the bare
    sent text, which a following tab would take for the server's draft."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    await other_tab_saves(client, conversation_id)
    fake_openai.gate_after = 2 if stream else 1
    fake_openai.script_stream(["Hel", "lo"])
    task = asyncio.create_task(
        send(client, conversation_id, "go", stream=stream, draft_seen="")
    )
    try:
        if stream:
            await first_delta_buffered(conversation_id)
        else:
            await wait_upstream_completion_called(fake_openai)
        assert (await cancel(client, conversation_id)).status_code == 200
    finally:
        fake_openai.gate.set()
    response = await task
    stored = (await get_detail(client, conversation_id))["draft"]
    assert stored == f"go\n{OTHER_TAB}"
    if stream:
        assert sse_events(response.text)[-1] == {"type": "cancelled", "draft": stored, "steps": 0}
    else:
        assert response.json() == {"cancelled": True, "draft": stored, "steps": 0}


@pytest.mark.parametrize("stream", [True, False])
async def test_a_failed_send_returns_the_merged_draft_another_tab_typed_under(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake, stream: bool
) -> None:
    await seed_model(app)
    conversation_id = await start_conversation(client)
    await other_tab_saves(client, conversation_id)
    fake_openai.script_stream(["par", "tial"], disconnect_after=2)
    response = await send(client, conversation_id, "go", stream=stream, draft_seen="")
    stored = (await get_detail(client, conversation_id))["draft"]
    assert stored == f"go\n{OTHER_TAB}"
    if stream:
        end = sse_events(response.text)[-1]
        assert end["type"] == "error" and end["draft"] == stored
    else:
        assert response.status_code == 502
        assert response.json()["draft"] == stored


@pytest.mark.parametrize("stream", [True, False])
async def test_a_preflight_stop_returns_the_merged_draft_another_tab_typed_under(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    await seed_model(app)
    conversation_id = await start_conversation(client)
    await other_tab_saves(client, conversation_id)
    probe = ParkedProbe(monkeypatch)
    task = asyncio.create_task(send(client, conversation_id, "go", stream=stream, draft_seen=""))
    try:
        await asyncio.wait_for(probe.entered.wait(), WAIT_TIMEOUT_S)
        assert (await cancel(client, conversation_id)).status_code == 200
    finally:
        probe.release.set()
    response = await task
    stored = (await get_detail(client, conversation_id))["draft"]
    assert stored == f"go\n{OTHER_TAB}"
    if stream:
        assert sse_events(response.text) == [{"type": "cancelled", "draft": stored}]
    else:
        assert response.json() == {"cancelled": True, "draft": stored}


async def test_a_stop_while_connecting_returns_the_merged_draft_another_tab_typed_under(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app)
    conversation_id = await start_conversation(client)
    await other_tab_saves(client, conversation_id)
    entered, release = asyncio.Event(), asyncio.Event()

    async def parked_connect(path: Path) -> Any:
        entered.set()
        await release.wait()
        return await connect(path)

    monkeypatch.setattr("bungalow.turnrun.connect", parked_connect)
    task = asyncio.create_task(send(client, conversation_id, "go", stream=True, draft_seen=""))
    try:
        await asyncio.wait_for(entered.wait(), timeout=WAIT_TIMEOUT_S)
        assert (await cancel(client, conversation_id)).status_code == 200
    finally:
        release.set()
    response = await task
    stored = (await get_detail(client, conversation_id))["draft"]
    assert stored == f"go\n{OTHER_TAB}"
    assert sse_events(response.text) == [{"type": "cancelled", "draft": stored, "steps": 0}]
