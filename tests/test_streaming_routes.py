"""Streaming relay + in-flight semantics through the HTTP surface.

Interaction model: httpx's ASGITransport buffers a response until the app has
fully produced it, so mid-flight interleaving cannot be exercised by reading
an SSE body incrementally. Instead the send runs as an asyncio task while the
FAKE UPSTREAM is gated (GatedFake): the generation is provably alive when the
test pokes at it through separate requests. Cancelling the client task severs
the SSE consumer exactly like a closed tab; the detached generation must not
care.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from conftest import as_user, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI

from bungalow import toolloop
from bungalow.db import connect, db_path
from bungalow.streamhub import hub

WAIT_TIMEOUT_S = 5.0


@pytest.fixture(autouse=True)
def every_delta(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests follow the relay delta by delta: no coalescing window."""
    monkeypatch.setattr(toolloop, "DELTA_FLUSH_S", 0)


class _GatedStream(httpx.AsyncByteStream):
    """Yields ``chunks``, pausing before index ``gate_after`` until ``gate``
    is set — the only way to hold a generation in flight under a buffering
    ASGITransport."""

    def __init__(self, chunks: list[bytes], gate_after: int, gate: asyncio.Event) -> None:
        self._chunks = chunks
        self._gate_after = gate_after
        self._gate = gate

    async def __aiter__(self):
        for index, chunk in enumerate(self._chunks):
            if index == self._gate_after:
                await self._gate.wait()
            yield chunk


class GatedFake(FakeOpenAI):
    """FakeOpenAI whose chat responses pause at a chosen point until ``gate``
    is set. ``gate_after=N`` pauses a STREAMED reply before its Nth SSE chunk
    (the role chunk is 0); for a NON-streaming reply only ``gate_after=0``
    gates (the whole JSON body is one chunk) — a higher value never fires.
    ``gate_after=None`` (default) means no gating."""

    def __init__(self, models: list[str] | None = None) -> None:
        super().__init__(models)
        self.gate = asyncio.Event()
        self.gate_after: int | None = None

    def _gated(self, response: httpx.Response, chunks: list[bytes]) -> httpx.Response:
        assert self.gate_after is not None
        return httpx.Response(
            200,
            headers=dict(response.headers),
            stream=_GatedStream(chunks, self.gate_after, self.gate),
        )

    def _stream_response(self, body: dict[str, Any]) -> httpx.Response:
        response = super()._stream_response(body)
        if self.gate_after is None:
            return response
        return self._gated(response, list(response.stream._chunks))

    def _completion_response(self, body: dict[str, Any]) -> httpx.Response:
        response = super()._completion_response(body)
        if self.gate_after is None:
            return response
        return self._gated(response, [response.content])


@pytest.fixture
def fake_openai() -> GatedFake:
    return GatedFake(models=["test-model"])


def sse_events(body: str) -> list[dict[str, Any]]:
    """Parse SSE text into event dicts, asserting each frame's ``event:``
    name matches its JSON payload's ``type``."""
    events: list[dict[str, Any]] = []
    for frame in body.strip().split("\n\n"):
        if frame.startswith(":"):
            continue  # a ping
        name: str | None = None
        data_lines: list[str] = []
        for line in frame.split("\n"):
            if line.startswith("event: "):
                name = line[len("event: ") :]
            elif line.startswith("data: "):
                data_lines.append(line[len("data: ") :])
        assert data_lines, f"SSE frame without data: {frame!r}"
        event = json.loads("\n".join(data_lines))
        assert name == event["type"]
        events.append(event)
    return events


async def start_conversation(client: httpx.AsyncClient, uid: str = "alice") -> str:
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model"},
        headers=as_user(uid),
    )
    assert response.status_code == 201
    return response.json()["id"]


async def send(
    client: httpx.AsyncClient,
    conversation_id: str,
    content: str,
    *,
    uid: str = "alice",
    **fields: Any,
) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": content, **fields},
        headers=as_user(uid),
    )


async def get_detail(
    client: httpx.AsyncClient, conversation_id: str, uid: str = "alice"
) -> dict[str, Any]:
    response = await client.get(
        f"/api/conversations/{conversation_id}", headers=as_user(uid)
    )
    assert response.status_code == 200
    return response.json()


async def wait_for(predicate: Callable[[], Awaitable[Any]]) -> Any:
    """Poll ``predicate`` until truthy (returning its value) or fail loudly."""
    deadline = asyncio.get_running_loop().time() + WAIT_TIMEOUT_S
    while True:
        result = await predicate()
        if result:
            return result
        assert asyncio.get_running_loop().time() < deadline, "condition never became true"
        await asyncio.sleep(0.005)


async def wait_subscribers(conversation_id: str, count: int) -> None:
    """Wait until ``count`` subscribers are caught up and parked on the
    generation's condition. Pokes an asyncio.Condition internal because the
    buffering transport hides when a reattach request has actually attached;
    a rename in CPython fails this loudly, not silently."""

    async def parked() -> bool:
        generation = hub.get(conversation_id)
        return generation is not None and len(generation._cond._waiters) >= count

    await wait_for(parked)


# --- streaming happy path ----------------------------------------------------


async def test_streaming_happy_path(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """SSE frames in order — reasoning deltas, content deltas, one done — and
    the whole exchange persisted with its toggle snapshots. The seeded row
    is Always on (no control): the send names no level and goes out plain."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.script_stream(
        [{"reasoning_content": "Think"}, {"reasoning_content": "ing"}, "Hel", "lo"],
        finish_reason="stop",
    )

    response = await send(client, conversation_id, "First question", stream=True)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = sse_events(response.text)
    assert [e["type"] for e in events] == ["reasoning", "reasoning", "content", "content", "done"]
    assert "".join(e["text"] for e in events[:2]) == "Thinking"
    assert "".join(e["text"] for e in events[2:4]) == "Hello"
    turn_id = events[-1].get("turn_id")
    assert events[-1] == {
        "type": "done",
        "content": "Hello",
        "reasoning": "Thinking",
        "finish_reason": "stop",
        "prompt_tokens": 3,  # M4: the fake counts the prompt's chars // 4
        "turn_id": turn_id,  # the user row's id, checked below
        "steps": 0,
    }

    # The upstream request streamed and asked for usage — the seeded
    # endpoint has send_include_usage on, 001's default; an Always-on row's
    # single fragment is {}.
    sent = fake_openai.last_body()
    assert sent["stream"] is True
    assert sent["stream_options"] == {"include_usage": True}
    assert "chat_template_kwargs" not in sent and "reasoning_effort" not in sent

    detail = await get_detail(client, conversation_id)
    assert detail["generating"] is False and "in_flight" not in detail
    assert detail["draft"] is None
    assert detail["title"] == "First question"
    user, assistant = detail["messages"]
    assert (user["role"], user["content"]) == ("user", "First question")
    assert user["id"] == turn_id == user["turn_id"] == assistant["turn_id"]
    assert assistant["role"] == "assistant"
    assert assistant["content"] == "Hello"
    assert assistant["reasoning"] == "Thinking"
    assert assistant["reasoning_enabled"] is True  # a trace was received
    assert user["reasoning_enabled"] is False
    # The resolved level rides both rows — the row's default, 'on'.
    assert (user["reasoning_level"], assistant["reasoning_level"]) == ("on", "on")
    assert assistant["streamed"] is True
    assert assistant["long_response"] is False
    # The assistant row stores the usage frame's count; user rows have none.
    assert (user["prompt_tokens"], assistant["prompt_tokens"]) == (None, 3)
    # Every message object carries attachments, an empty array when none.
    assert user["attachments"] == []
    assert assistant["attachments"] == []


async def test_stream_send_checks_availability_first(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.models = []
    response = await send(client, conversation_id, "hello?", stream=True)
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "error": "model_unavailable",
        "reason": "model_not_listed",
    }


# --- disconnect persistence --------------------------------------------------


async def test_disconnect_leaves_generation_running_and_persists(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """Dropping the SSE consumer mid-stream must not kill the generation: the
    detached task owns persistence, so the reply lands anyway."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.gate_after = 2  # role and "Hello, " flow; pause before "world"
    fake_openai.script_stream(["Hello, ", "world"])

    task = asyncio.create_task(send(client, conversation_id, "question", stream=True))
    try:

        async def first_delta_buffered() -> bool:
            generation = hub.get(conversation_id)
            return generation is not None and len(generation.events) >= 1

        await wait_for(first_delta_buffered)
        task.cancel()  # the consumer vanishes mid-stream
        with pytest.raises(asyncio.CancelledError):
            await task
        detail = await get_detail(client, conversation_id)
        assert detail["generating"] is True  # still generating, sans consumer
    finally:
        fake_openai.gate.set()

    async def settled() -> Any:
        detail = await get_detail(client, conversation_id)
        return None if detail["generating"] else detail

    detail = await wait_for(settled)
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
    assert detail["messages"][1]["content"] == "Hello, world"
    assert detail["messages"][1]["streamed"] is True
    assert detail["draft"] is None
    assert detail["title"] == "question"


# --- reattach ----------------------------------------------------------------


async def test_reattach_replays_full_stream(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """A second subscriber attaching mid-flight gets every event from the
    start (replay), then follows live to the same terminal event."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.gate_after = 3  # role, "One", "Two" flow; pause before "Three"
    fake_openai.script_stream(["One", "Two", "Three"])

    first = asyncio.create_task(send(client, conversation_id, "q", stream=True))
    try:

        async def two_deltas_buffered() -> bool:
            generation = hub.get(conversation_id)
            return generation is not None and len(generation.events) >= 2

        await wait_for(two_deltas_buffered)
        second = asyncio.create_task(
            client.get(
                f"/api/conversations/{conversation_id}/stream", headers=as_user("alice")
            )
        )
        # Both the original relay and the reattach must be attached and caught
        # up before the gate opens, or the replay claim proves nothing.
        await wait_subscribers(conversation_id, 2)
        assert (await get_detail(client, conversation_id))["generating"] is True
    finally:
        fake_openai.gate.set()

    first_events = sse_events((await first).text)
    reattach_response = await second
    assert reattach_response.status_code == 200
    assert reattach_response.headers["content-type"].startswith("text/event-stream")
    assert sse_events(reattach_response.text) == first_events
    assert [e["type"] for e in first_events] == ["content", "content", "content", "done"]
    assert first_events[-1]["content"] == "OneTwoThree"


def sse_ids(body: str) -> list[str]:
    return [
        line[len("id: ") :]
        for frame in body.strip().split("\n\n")
        for line in frame.split("\n")
        if line.startswith("id: ")
    ]


async def test_reattach_after_an_applied_frame_resumes_after_it(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """Every frame carries ``<generation>:<index>``. A reattach naming the
    last frame it applied gets only what follows, so a dropped connection's
    view goes on instead of being rebuilt; one naming another generation, an
    index the generation never buffered, or nothing parseable starts over,
    and its first frame (index 0) says so."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.gate_after = 3
    fake_openai.script_stream(["One", "Two", "Three"])
    path = f"/api/conversations/{conversation_id}/stream"

    first = asyncio.create_task(send(client, conversation_id, "q", stream=True))
    try:

        async def two_deltas_buffered() -> bool:
            generation = hub.get(conversation_id)
            return generation is not None and len(generation.events) >= 2

        await wait_for(two_deltas_buffered)
        generation = hub.get(conversation_id)
        assert generation is not None
        gid = generation.id
        attaches = {
            after: asyncio.create_task(
                client.get(path, params={"after": after}, headers=as_user("alice"))
            )
            for after in (
                f"{gid}:0", f"{gid}:1", "other:0", f"{gid}:99", f"{gid}:x", f"{gid}:²", "junk"
            )
        }
        await wait_subscribers(conversation_id, 1 + len(attaches))
    finally:
        fake_openai.gate.set()

    first_text = (await first).text
    assert sse_ids(first_text) == [f"{gid}:{i}" for i in range(4)]
    replies = {after: (await task).text for after, task in attaches.items()}
    resumed = sse_events(replies[f"{gid}:0"])
    assert [e.get("text", e.get("content")) for e in resumed] == ["Two", "Three", "OneTwoThree"]
    # The send stream and a reattach number the same event alike: an event the
    # send stream relays outside the hub's list would shift every later index.
    assert resumed == sse_events(first_text)[1:]
    assert sse_ids(replies[f"{gid}:0"]) == [f"{gid}:1", f"{gid}:2", f"{gid}:3"]
    assert sse_ids(replies[f"{gid}:1"]) == [f"{gid}:2", f"{gid}:3"]
    for after in ("other:0", f"{gid}:99", f"{gid}:x", f"{gid}:²", "junk"):
        assert sse_events(replies[after]) == sse_events(first_text), after
        assert sse_ids(replies[after])[0] == f"{gid}:0", after


async def test_reattach_idle_and_foreign_are_404(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    conversation_id = await start_conversation(client)
    response = await client.get(
        f"/api/conversations/{conversation_id}/stream", headers=as_user("alice")
    )
    assert response.status_code == 404  # nothing generating: client refetches

    fake_openai.gate_after = 1
    fake_openai.script_stream(["x"])
    task = asyncio.create_task(send(client, conversation_id, "q", stream=True))
    try:

        async def registered() -> bool:
            return hub.get(conversation_id) is not None

        await wait_for(registered)
        # Foreign user: the live stream is as invisible as the conversation.
        response = await client.get(
            f"/api/conversations/{conversation_id}/stream", headers=as_user("bob")
        )
        assert response.status_code == 404
    finally:
        fake_openai.gate.set()
    assert sse_events((await task).text)[-1]["type"] == "done"


# --- one generation per conversation ----------------------------------------


async def test_second_send_while_in_flight_is_409(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.gate_after = 1
    fake_openai.script_stream(["slow reply"])

    task = asyncio.create_task(send(client, conversation_id, "first", stream=True))
    try:
        # Baseline only once the first send's completion POST is recorded —
        # hub registration alone races the detached task's upstream call, and
        # the zero-upstream-calls assertion below needs a settled count.
        async def upstream_called() -> bool:
            return any(
                request.url.path == "/v1/chat/completions"
                for request in fake_openai.requests
            )

        await wait_for(upstream_called)
        requests_before = len(fake_openai.requests)
        for streamed in (False, True):
            response = await send(client, conversation_id, "impatient", stream=streamed)
            assert response.status_code == 409
            assert response.json()["detail"] == {"error": "already_generating"}
        # Rejected before anything upstream: no probe, no completion call.
        assert len(fake_openai.requests) == requests_before
    finally:
        fake_openai.gate.set()

    assert sse_events((await task).text)[-1]["type"] == "done"
    detail = await get_detail(client, conversation_id)
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]


# --- error rollback ----------------------------------------------------------


async def test_midstream_error_rolls_back_and_writes_draft(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """Upstream dies mid-stream: the partial vanishes, the content returns as
    the server-side draft, and the stream ends with one error event."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    # A prior successful exchange pins rollback precision.
    fake_openai.script_stream(["fine"])
    response = await send(client, conversation_id, "turn one", stream=True)
    assert sse_events(response.text)[-1]["type"] == "done"

    fake_openai.script_stream(["par", "tial"], disconnect_after=2)
    response = await send(client, conversation_id, "doomed", stream=True)
    assert response.status_code == 200  # the failure arrives as an SSE event
    events = sse_events(response.text)
    assert [e["type"] for e in events] == ["content", "error"]
    assert events[0]["text"] == "par"
    assert events[-1] == {
        "type": "error",
        "error": "upstream_unreachable",
        "status": None,
        "code": None,
        "detail": "endpoint unreachable",
        "draft": "doomed",
        "steps": 0,
    }

    detail = await get_detail(client, conversation_id)
    assert [m["content"] for m in detail["messages"]] == ["turn one", "fine"]
    assert detail["draft"] == "doomed"
    assert detail["generating"] is False
    assert detail["title"] == "turn one"


async def test_midstream_timeout_error_event_is_upstream_timeout(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """The idle-gap timeout funnels into the normal error path under its
    OWN code: the model was reached and went quiet, so the client must
    not flip availability — a plain unreachable stays a distinct event."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.script_stream(["par", "tial"], timeout_after=2)
    response = await send(client, conversation_id, "too slow", stream=True)
    assert response.status_code == 200
    events = sse_events(response.text)
    assert events[-1] == {
        "type": "error",
        "error": "upstream_timeout",
        "status": None,
        "code": None,
        "detail": "the model was reached but did not answer in time",
        "draft": "too slow",
        "steps": 0,
    }
    detail = await get_detail(client, conversation_id)
    assert detail["messages"] == []
    assert detail["draft"] == "too slow"


async def test_stream_rejection_error_event_carries_the_gateway_code(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """The error event's ``code`` is the router's reason token — the
    client maps 503 + ``model_not_running`` to "not listed" and a 504
    ``upstream_timeout`` to "retry", never to "start the model"."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.fail_status = 504
    fake_openai.fail_body = {"error": {"code": "upstream_timeout", "message": "slow"}}
    response = await send(client, conversation_id, "patience", stream=True)
    events = sse_events(response.text)
    assert events == [
        {
            "type": "error",
            "error": "upstream_rejected",
            "status": 504,
            "code": "upstream_timeout",
            "detail": "upstream rejected (504)",
            "draft": "patience",
            "steps": 0,
        }
    ]
    assert (await get_detail(client, conversation_id))["messages"] == []


# --- mid-flight rename is never reverted -------------------------------------


async def wait_upstream_completion_called(fake: GatedFake) -> None:
    """Wait until the detached task's completion POST is recorded — the only
    point where it is provably past the user-message commit and parked on the
    gated upstream."""

    async def called() -> bool:
        return any(
            request.url.path == "/v1/chat/completions" for request in fake.requests
        )

    await wait_for(called)


async def test_rename_during_generation_survives_completion(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """A rename landing while a non-first turn is in flight must survive the
    generation's completion write (which used to write back the title it
    snapshotted at send time)."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.script_stream(["fine"])
    response = await send(client, conversation_id, "first question", stream=True)
    assert sse_events(response.text)[-1]["type"] == "done"

    fake_openai.gate_after = 1
    fake_openai.script_stream(["slow reply"])
    task = asyncio.create_task(send(client, conversation_id, "turn two", stream=True))
    try:
        await wait_upstream_completion_called(fake_openai)
        response = await client.put(
            f"/api/conversations/{conversation_id}",
            json={"title": "My renamed chat"},
            headers=as_user("alice"),
        )
        assert response.status_code == 200
    finally:
        fake_openai.gate.set()

    assert sse_events((await task).text)[-1]["type"] == "done"
    detail = await get_detail(client, conversation_id)
    assert detail["title"] == "My renamed chat"
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant", "user", "assistant"]


async def test_rename_during_first_send_beats_auto_title(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """Same race on the FIRST send: an explicit rename beats the auto-title
    (the guarded UPDATE only retitles the untouched placeholder)."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.gate_after = 1
    fake_openai.script_stream(["slow reply"])
    task = asyncio.create_task(send(client, conversation_id, "auto title source", stream=True))
    try:
        await wait_upstream_completion_called(fake_openai)
        response = await client.put(
            f"/api/conversations/{conversation_id}",
            json={"title": "Named before it landed"},
            headers=as_user("alice"),
        )
        assert response.status_code == 200
    finally:
        fake_openai.gate.set()

    assert sse_events((await task).text)[-1]["type"] == "done"
    detail = await get_detail(client, conversation_id)
    assert detail["title"] == "Named before it landed"


# --- toggle snapshots --------------------------------------------------------


async def test_toggle_snapshots_persisted_on_message_rows(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """The streaming toggle snapshots as before; M3.5: ``reasoning_level`` is
    the RESOLVED id on both rows (the switch's ``on`` when asked, its default
    ``off`` when not) and ``reasoning_enabled`` records a received trace —
    never on the user row, on the assistant row only when one arrived. M5.2:
    ``long_response`` is history — a request field that is ignored, a column
    that stays 0 on every new row, still on the wire for old rows."""
    await seed_model(app, preset="switch_enable_thinking")
    conversation_id = await start_conversation(client)
    fake_openai.script_stream(
        [{"reasoning_content": "hmm"}, "long answer"], finish_reason="length"
    )
    response = await send(
        client, conversation_id, "go long", stream=True, reasoning_level="on", long_response=True
    )
    # Truncation honesty reaches the client for the footer...
    assert sse_events(response.text)[-1]["finish_reason"] == "length"
    # ...the one cap went out whole (the gate reserved it plus the margin),
    # and the level picked the switch's ON fragment.
    assert fake_openai.last_body()["max_tokens"] == 4096
    assert fake_openai.last_body()["chat_template_kwargs"] == {"enable_thinking": True}

    fake_openai.script_stream(["plain answer"])
    response = await send(client, conversation_id, "and normally")
    assert response.status_code == 201
    assert fake_openai.last_body()["chat_template_kwargs"] == {"enable_thinking": False}
    assistant = response.json()["assistant_message"]
    assert (assistant["reasoning_enabled"], assistant["streamed"], assistant["long_response"]) == (
        False,
        False,
        False,
    )
    assert assistant["reasoning_level"] == "off"

    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute(
            "SELECT role, reasoning_enabled, reasoning_level, streamed, long_response FROM messages"
            " WHERE conversation_id = ? ORDER BY created_at, rowid",
            (conversation_id,),
        )
        rows = [tuple(row) for row in await cursor.fetchall()]
    finally:
        await db.close()
    assert rows == [
        ("user", 0, "on", 1, 0),
        ("assistant", 1, "on", 1, 0),
        ("user", 0, "off", 0, 0),
        ("assistant", 0, "off", 0, 0),
    ]


# --- reasoning stripped from history -----------------------------------------


async def test_reasoning_not_resent_in_history_without_resend_reasoning(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """The M1 rule holds for every row without ``resend_reasoning`` (the
    shipped default); the replay case is in test_conversations."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.script_stream([{"reasoning_content": "secret chain"}, "The answer"])
    response = await send(client, conversation_id, "why?", stream=True)
    assert sse_events(response.text)[-1]["reasoning"] == "secret chain"

    fake_openai.script_stream(["second reply"])
    response = await send(client, conversation_id, "and then?")
    assert response.status_code == 201
    sent = fake_openai.last_body()
    # Exact shape: role+content only — no reasoning field, no reasoning text.
    assert sent["messages"] == [
        {"role": "user", "content": "why?"},
        {"role": "assistant", "content": "The answer"},
        {"role": "user", "content": "and then?"},
    ]
    assert "secret chain" not in json.dumps(sent)


# --- non-streaming sends share the in-flight machinery ------------------------


async def test_nonstream_send_registers_in_flight_and_reattach(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """stream=false runs the same detached generation — and, always-stream
    being presentation-only, the same STREAMED engine call: other devices see
    generating=true and can reattach to the live deltas; the buffered response
    returns the M0 JSON shape once the task lands."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.gate_after = 0  # park the streamed reply before anything flows
    fake_openai.script_stream(["late reply"])

    task = asyncio.create_task(send(client, conversation_id, "patience", stream=False))
    try:

        async def registered() -> bool:
            return hub.get(conversation_id) is not None

        await wait_for(registered)
        # Registration and the user-row INSERT are separate awaits inside the
        # detached task, so registration alone does not imply the row is
        # committed; the gated reply holds the flight open while we poll.
        async def user_row_visible() -> dict[str, Any] | None:
            detail = await get_detail(client, conversation_id)
            return detail if detail["messages"] else None

        detail = await wait_for(user_row_visible)
        assert detail["generating"] is True
        # The user message is already visible to other devices mid-flight.
        assert [m["role"] for m in detail["messages"]] == ["user"]

        reattach = asyncio.create_task(
            client.get(
                f"/api/conversations/{conversation_id}/stream", headers=as_user("alice")
            )
        )
        # Subscribers parked: the awaiting POST plus the reattach.
        await wait_subscribers(conversation_id, 2)
    finally:
        fake_openai.gate.set()

    response = await task
    assert response.status_code == 201
    result = response.json()
    assert result["user_message"]["content"] == "patience"
    assert result["assistant_message"]["content"] == "late reply"
    assert result["assistant_message"]["finish_reason"] == "stop"
    assert result["assistant_message"]["streamed"] is False

    # The reattaching device gets the live deltas even though the sender asked
    # for the buffered shape — the withholding is the SENDER's presentation.
    assert sse_events((await reattach).text) == [
        {"type": "content", "text": "late reply"},
        {
            "type": "done",
            "content": "late reply",
            "reasoning": None,
            "finish_reason": "stop",
            "prompt_tokens": 2,
            "turn_id": result["user_message"]["id"],
            "steps": 0,
        },
    ]
    assert result["assistant_message"]["prompt_tokens"] == 2
    detail = await get_detail(client, conversation_id)
    assert detail["generating"] is False
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]


# --- always-stream -----------------------------------------------------


async def test_always_stream_upstream_for_both_presentation_modes(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """The engine call carries stream:true for BOTH presentation modes; the
    request's stream flag only picks the HTTP response shape and the
    ``streamed`` snapshot."""
    await seed_model(app)
    conversation_id = await start_conversation(client)

    fake_openai.script_stream(["sse reply"])
    response = await send(client, conversation_id, "as sse", stream=True)
    assert response.headers["content-type"].startswith("text/event-stream")
    assert sse_events(response.text)[-1]["content"] == "sse reply"
    assert fake_openai.last_body()["stream"] is True

    fake_openai.script_stream(["buffered reply"])
    response = await send(client, conversation_id, "as json", stream=False)
    assert response.status_code == 201
    assert fake_openai.last_body()["stream"] is True  # streamed upstream anyway
    assistant = response.json()["assistant_message"]
    assert assistant["content"] == "buffered reply"  # served BY the scripted stream
    assert assistant["streamed"] is False  # snapshot records presentation, not the wire


async def test_endpoint_that_ignores_stream_true_fails_loudly(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """An endpoint that cannot stream fails loudly at send — degrading to a
    buffered reply is a non-goal. A 200 JSON completion in answer to
    stream:true must surface as the error event (SSE) / 502 (buffered) with
    rollback-to-draft — never persist an empty assistant message, set the
    title, or eat the reply as success."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    # The fake now ignores stream:true and answers the buffered JSON shape.
    fake_openai._stream_response = fake_openai._completion_response  # type: ignore[method-assign]

    response = await send(client, conversation_id, "will not stream", stream=True)
    assert response.status_code == 200  # the failure arrives as an SSE event
    events = sse_events(response.text)
    assert [e["type"] for e in events] == ["error"]
    assert events[0]["error"] == "upstream_rejected"
    assert events[0]["draft"] == "will not stream"

    detail = await get_detail(client, conversation_id)
    assert detail["messages"] == []  # no user row, no empty assistant row
    assert detail["draft"] == "will not stream"
    assert detail["title"] == "New conversation"  # auto-title never fired
    assert detail["generating"] is False

    # The buffered presentation gets the loud 502 — same generation path.
    # As the client sends: no save first, the last-saved draft named.
    response = await send(
        client, conversation_id, "still will not", stream=False, draft_seen="will not stream"
    )
    assert response.status_code == 502
    body = response.json()
    assert body["error"] == "upstream_rejected"
    assert body["draft"] == "still will not"
    detail = await get_detail(client, conversation_id)
    assert detail["messages"] == []
    assert detail["draft"] == "still will not"


async def test_generating_since_present_in_flight_and_absent_after(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """The server-anchored elapsed timer: conversation detail carries
    ``generating_since`` (ISO-8601 UTC, the generation's wall-clock start)
    exactly while in flight — reattaching clients read it from the detail;
    the SSE vocabulary stays untouched."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    before = datetime.now(UTC)
    fake_openai.gate_after = 1
    fake_openai.script_stream(["slow"])

    task = asyncio.create_task(send(client, conversation_id, "q", stream=True))
    try:
        await wait_upstream_completion_called(fake_openai)
        detail = await get_detail(client, conversation_id)
        assert detail["generating"] is True
        since = datetime.fromisoformat(detail["generating_since"])
        assert since.tzinfo is not None  # aware UTC, computable on any device
        assert before <= since <= datetime.now(UTC)
        generation = hub.get(conversation_id)
        assert generation is not None
        assert detail["generating_since"] == generation.started_at.isoformat()
    finally:
        fake_openai.gate.set()

    assert sse_events((await task).text)[-1]["type"] == "done"
    detail = await get_detail(client, conversation_id)
    assert detail["generating"] is False
    assert "generating_since" not in detail
