"""Lifecycle hardening through the HTTP surface.

Delete during generation: deleting a conversation mid-generation used to 500 the open send
(FK violation) and leave a task no route could ever cancel — the hub's one
cancel call site sat behind the row the delete removed. DELETE now winds the
generation down first (cancel → bounded wait → row removal). Residual: a
DELETE completing inside a concurrent send's PRE-FLIGHT window (before
hub.start) finds nothing to wind down; the task's FK failure is classified
as ``conversation_gone``, not an internal 500.

Shutdown: lifespan shutdown used to close the HTTP client and nothing else,
stranding an unanswered user message. It now drains in-flight generations
with the same rollback-to-draft a user Cancel gets, then closes the client.
Residual: under real uvicorn that drain only RUNS once open connections are
gone, so the Dockerfile CMD's --timeout-graceful-shutdown is part of the fix
— covered here by real-server (uvicorn ``Server.serve``) tests, because the
lifespan-context test cannot see server-level ordering.

Same interaction model as test_streaming_routes: ASGITransport buffers
responses, so the in-flight generation is held open by gating the fake
upstream while the send runs as an asyncio task.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator

import aiosqlite
import httpx
import pytest
import uvicorn
from conftest import as_user, make_settings, seed_model
from fastapi import FastAPI
from test_cancel import first_delta_buffered
from test_streaming_routes import (
    WAIT_TIMEOUT_S,
    GatedFake,
    _GatedStream,
    get_detail,
    send,
    sse_events,
    start_conversation,
    wait_for,
    wait_upstream_completion_called,
)

from bungalow.db import connect, db_path
from bungalow.main import create_app
from bungalow.streamhub import hub


class PreflightGatedFake(GatedFake):
    """GatedFake that can ALSO park ``GET /v1/models`` (``gate_models=True``,
    released by ``models_gate``) — holding a send inside its pre-flight
    availability probe, the window where a concurrent DELETE finds no
    generation registered for wind_down to cancel."""

    def __init__(self, models: list[str] | None = None) -> None:
        super().__init__(models)
        self.models_gate = asyncio.Event()
        self.gate_models = False

    def _handle(self, request: httpx.Request) -> httpx.Response:
        response = super()._handle(request)
        if (
            self.gate_models
            and request.method == "GET"
            and request.url.path.endswith("/v1/models")
        ):
            return httpx.Response(
                200,
                headers=dict(response.headers),
                stream=_GatedStream([response.content], 0, self.models_gate),
            )
        return response


@pytest.fixture
def fake_openai() -> PreflightGatedFake:
    return PreflightGatedFake(models=["test-model"])


# Bodyless DELETEs still need the CSRF content-type (the check stays dumb).
JSON = {"Content-Type": "application/json"}


async def delete(
    client: httpx.AsyncClient, conversation_id: str, uid: str = "alice"
) -> httpx.Response:
    return await client.delete(
        f"/api/conversations/{conversation_id}", headers=as_user(uid) | JSON
    )


# --- D1: delete during an in-flight generation --------------------------------


async def test_delete_mid_generation_cancels_task_and_deletes(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """The audit's exact scenario: DELETE while a generation is parked
    mid-stream → 204, the task gone from the hub, and the parked subscriber
    gets a terminal event (``cancelled``) — no 500, no FK violation.
    Pre-fix the delete removed the row under the running task, which died on
    the assistant-message INSERT (IntegrityError → 500) and stayed
    uncancellable by any route."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.gate_after = 2  # role + "Hel" flow; parked before "lo"
    fake_openai.script_stream(["Hel", "lo"])

    task = asyncio.create_task(send(client, conversation_id, "doomed", stream=True))
    try:
        await first_delta_buffered(conversation_id)
        response = await delete(client, conversation_id)
        assert response.status_code == 204
    finally:
        fake_openai.gate.set()

    events = sse_events((await task).text)
    assert events[-1]["type"] == "cancelled"  # a terminal event, not silence
    assert hub.get(conversation_id) is None  # the hub entry went with the task

    response = await client.get(
        f"/api/conversations/{conversation_id}", headers=as_user("alice")
    )
    assert response.status_code == 404  # the row is gone
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ?",
            (conversation_id,),
        )
        row = await cursor.fetchone()
        assert row is not None and row["n"] == 0  # no orphaned message rows
    finally:
        await db.close()


async def test_delete_mid_generation_settles_buffered_send_without_500(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """The audit reproduced D1 against a buffered POST /messages (held open
    76s, then 500 + IntegrityError). Post-fix the buffered send settles
    exactly like a user Cancel: 200 ``{cancelled, draft}``."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.gate_after = 1  # role flows; parked before the delta
    fake_openai.script_stream(["never lands"])

    task = asyncio.create_task(send(client, conversation_id, "doomed", stream=False))
    try:
        await wait_upstream_completion_called(fake_openai)
        response = await delete(client, conversation_id)
        assert response.status_code == 204
    finally:
        fake_openai.gate.set()

    response = await task
    assert response.status_code == 200
    assert response.json() == {"cancelled": True, "draft": "doomed", "steps": 0}
    assert hub.get(conversation_id) is None
    assert (await delete(client, conversation_id)).status_code == 404  # already gone


async def test_delete_waits_out_a_settling_persist(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """Deliberate sequencing: an outcome past the persistence barrier is not
    cancelled (same contract as user Cancel) — the delete WAITS for it to
    land, then removes the row. Subscribers get their ``done``; nothing
    500s."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.gate_after = 3  # role, "reply", finish flow; parked before [DONE]
    fake_openai.script_stream(["reply"])

    send_task = asyncio.create_task(send(client, conversation_id, "keep me", stream=True))
    try:
        await first_delta_buffered(conversation_id)
        generation = hub.get(conversation_id)
        assert generation is not None and not generation.done
        generation.begin_persist()  # the barrier, as crossed when [DONE] arrives

        delete_task = asyncio.create_task(delete(client, conversation_id))
        for _ in range(10):
            await asyncio.sleep(0.005)
        assert not delete_task.done()  # parked on the wind-down, row still present
        assert not generation.cancelled  # settling: the delete never cancels it
    finally:
        fake_openai.gate.set()

    assert (await delete_task).status_code == 204
    events = sse_events((await send_task).text)
    assert [e["type"] for e in events] == ["content", "done"]  # the reply landed first
    assert hub.get(conversation_id) is None
    response = await client.get(
        f"/api/conversations/{conversation_id}", headers=as_user("alice")
    )
    assert response.status_code == 404


async def test_delete_while_idle_is_unchanged(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """Control: no in-flight generation — the wind-down is a no-op and the
    delete behaves as it always did."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.script_stream(["fine"])
    response = await send(client, conversation_id, "hello", stream=True)
    assert sse_events(response.text)[-1]["type"] == "done"

    assert (await delete(client, conversation_id)).status_code == 204
    response = await client.get(
        f"/api/conversations/{conversation_id}", headers=as_user("alice")
    )
    assert response.status_code == 404


# --- D8: lifespan shutdown drains in-flight generations -----------------------


async def test_lifespan_shutdown_drains_generation_to_draft(
    tmp_path, fake_openai: GatedFake
) -> None:
    """Restart mid-generation must not strand the user's turn: lifespan exit
    cancels the parked generation with user-Cancel semantics — the user
    message rolls back, the content lands in ``conversations.draft``,
    subscribers get the ``cancelled`` terminal — before the upstream client
    closes."""
    settings = make_settings(tmp_path / "data")
    application = create_app(settings, transport=fake_openai.transport)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        try:
            async with application.router.lifespan_context(application):
                await seed_model(application)
                conversation_id = await start_conversation(client)
                fake_openai.gate_after = 2  # role + "Hel" flow; parked before "lo"
                fake_openai.script_stream(["Hel", "lo"])
                task = asyncio.create_task(
                    send(client, conversation_id, "stranded?", stream=True)
                )
                await first_delta_buffered(conversation_id)
                # Exiting the lifespan context here IS the shutdown under test.

            # Bounded: with the drain gone, the send would stay parked forever
            # (the pre-fix behavior) — this must fail, not hang.
            response = await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)
            events = sse_events(response.text)
            assert events[-1] == {"type": "cancelled", "draft": "stranded?", "steps": 0}
        finally:
            fake_openai.gate.set()  # on failure, let the parked stream unwind

    assert hub.get(conversation_id) is None
    assert application.state.http.is_closed  # drained first, then closed

    db = await connect(db_path(settings.data_dir))
    try:
        cursor = await db.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ?",
            (conversation_id,),
        )
        row = await cursor.fetchone()
        assert row is not None and row["n"] == 0  # the user message rolled back
        cursor = await db.execute(
            "SELECT draft FROM conversations WHERE id = ?", (conversation_id,)
        )
        conversation = await cursor.fetchone()
        assert conversation is not None and conversation["draft"] == "stranded?"
    finally:
        await db.close()


# --- D1 residual: DELETE inside a concurrent send's pre-flight window ---------


async def wait_models_probe_called(fake: PreflightGatedFake) -> None:
    """Wait until the send's availability probe reached the fake — the send is
    provably parked inside its pre-flight window, before hub.start."""

    async def called() -> bool:
        return any(
            request.method == "GET" and request.url.path.endswith("/v1/models")
            for request in fake.requests
        )

    await wait_for(called)


async def count_messages(data_dir, conversation_id: str) -> int:
    db = await connect(db_path(data_dir))
    try:
        cursor = await db.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ?",
            (conversation_id,),
        )
        row = await cursor.fetchone()
        assert row is not None
        return int(row["n"])
    finally:
        await db.close()


async def test_delete_inside_preflight_window_classifies_conversation_gone(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: PreflightGatedFake
) -> None:
    """A DELETE that completes while the send is parked on its availability
    probe finds no generation to wind down and removes the row; the task then
    registers and its first INSERT hits the FK. That is the delete race, not a
    crash: the stream must end with the distinct ``conversation_gone`` error
    event (pre-fix: ``internal``), with no orphaned rows and no upstream
    send."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.gate_models = True

    task = asyncio.create_task(send(client, conversation_id, "racing", stream=True))
    try:
        await wait_models_probe_called(fake_openai)
        response = await delete(client, conversation_id)
        assert response.status_code == 204  # nothing in flight: a plain delete
    finally:
        fake_openai.models_gate.set()

    events = sse_events((await task).text)
    assert events[-1]["type"] == "error"
    assert events[-1]["error"] == "conversation_gone"
    assert events[-1]["draft"] == "racing"  # the composer text is not lost
    assert hub.get(conversation_id) is None
    # Failed at the INSERT: the model was never called, nothing orphaned.
    assert not any(
        request.url.path.endswith("/v1/chat/completions")
        for request in fake_openai.requests
    )
    assert await count_messages(app.state.settings.data_dir, conversation_id) == 0


async def test_delete_inside_preflight_window_buffered_send_is_404_not_500(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: PreflightGatedFake
) -> None:
    """The buffered twin: the ``stream=false`` response maps the race to the
    same 404 any route gives for a missing conversation — the audit-adjacent
    500/'internal' shape is gone."""
    await seed_model(app)
    conversation_id = await start_conversation(client)
    fake_openai.gate_models = True

    task = asyncio.create_task(send(client, conversation_id, "racing", stream=False))
    try:
        await wait_models_probe_called(fake_openai)
        assert (await delete(client, conversation_id)).status_code == 204
    finally:
        fake_openai.models_gate.set()

    response = await task
    assert response.status_code == 404
    assert response.json()["detail"] == "conversation not found"
    assert hub.get(conversation_id) is None
    assert await count_messages(app.state.settings.data_dir, conversation_id) == 0


async def test_integrity_error_with_row_present_stays_internal(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control for the classifier: an IntegrityError whose conversation row
    still EXISTS is not the delete race — it must keep the generic internal
    handling, rollback-to-draft included."""
    await seed_model(app)
    conversation_id = await start_conversation(client)

    async def explode(*args: object, **kwargs: object) -> AsyncIterator[dict]:
        raise aiosqlite.IntegrityError("scripted integrity failure")
        yield {}  # unreachable; makes this an async generator like the real one

    monkeypatch.setattr(
        "bungalow.routes.conversations.upstream.chat_completion_stream", explode
    )
    response = await send(client, conversation_id, "still here", stream=True)
    events = sse_events(response.text)
    assert events[-1]["type"] == "error"
    assert events[-1]["error"] == "internal"  # row present ⇒ not conversation_gone

    detail = await get_detail(client, conversation_id)
    assert detail["messages"] == []  # rolled back...
    assert detail["draft"] == "still here"  # ...to the draft


# --- D8 residual: the drain must be reachable under a real server -------------


async def _serve_app(
    application: FastAPI, *, timeout_graceful_shutdown: int | None
) -> tuple[uvicorn.Server, "asyncio.Task[None]", int]:
    """Run the app under a real uvicorn Server on an ephemeral port, in this
    event loop — the only way to exercise uvicorn's shutdown ordering
    (connection wait → task cancel → lifespan shutdown) with the fake
    upstream transport still injectable."""
    config = uvicorn.Config(
        app=application,
        host="127.0.0.1",
        port=0,
        log_level="warning",
        timeout_graceful_shutdown=timeout_graceful_shutdown,
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            task.result()
            raise AssertionError("uvicorn exited before startup")
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, task, port


async def _attach_streaming_send(
    client: httpx.AsyncClient, conversation_id: str, content: str
) -> tuple[httpx.Response, AsyncIterator[str]]:
    """Open a real SSE send and read up to the first data frame — the client
    is provably attached to the generation over a live server connection.

    Returns the line iterator too: the caller MUST keep it referenced while
    the attachment matters — an abandoned async generator is GC-finalized,
    its aclose() unwinds the httpx stream, and the resulting client-side
    disconnect frees the server connection (the no-timeout control below
    caught exactly that: shutdown sailed through with a provably detached
    client)."""
    request = client.build_request(
        "POST",
        f"/api/conversations/{conversation_id}/messages",
        json={"content": content, "stream": True},
        headers=as_user("alice"),
    )
    response = await client.send(request, stream=True)
    assert response.status_code == 200
    lines = response.aiter_lines()
    async for line in lines:
        if line.startswith("data: "):
            return response, lines
    raise AssertionError("stream closed before the first delta")


async def _drain_serve_task(
    server: uvicorn.Server,
    serve_task: "asyncio.Task[None]",
    fake_openai: GatedFake,
) -> None:
    """Failure-path cleanup: unpark the upstream so the server can exit, then
    cancel outright if it still won't."""
    fake_openai.gate.set()
    if not serve_task.done():
        server.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(serve_task), timeout=5)
    if not serve_task.done():
        serve_task.cancel()
        with contextlib.suppress(BaseException):
            await serve_task


async def test_sigterm_with_attached_client_reaches_the_drain(
    tmp_path, fake_openai: PreflightGatedFake
) -> None:
    """The audit's live reproduction of the D8 residual: uvicorn fires
    lifespan shutdown only after open connections close, and a send holds its
    POST open for the whole generation — so without a graceful-shutdown
    timeout, SIGTERM mid-generation never reached ``hub.drain()`` while a
    client was attached (the container then hit its stop-grace SIGKILL, DB
    left with the stranded user message). With the timeout — the Dockerfile
    CMD's ``--timeout-graceful-shutdown`` — uvicorn cancels the subscriber's
    request task at the deadline; the hub-owned generation task survives, and
    the drain lands the rollback-to-draft. The lifespan-context test above
    cannot see this ordering; a real server can."""
    settings = make_settings(tmp_path / "data")
    application = create_app(settings, transport=fake_openai.transport)
    server, serve_task, port = await _serve_app(application, timeout_graceful_shutdown=1)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            await seed_model(application)
            conversation_id = await start_conversation(client)
            fake_openai.gate_after = 2  # role + "Hel" flow; parked before "lo"
            fake_openai.script_stream(["Hel", "lo"])
            response, lines = await _attach_streaming_send(
                client, conversation_id, "stranded?"
            )

            # Precisely what handle_exit(SIGTERM) sets server-side; calling
            # handle_exit itself would ALSO capture the signal for re-raise
            # after serve() returns, killing the test process.
            server.should_exit = True
            # Bounded well above the 1s graceful timeout + drain: pre-fix this
            # wait never returns (the audit measured 20s+ still alive).
            await asyncio.wait_for(serve_task, timeout=10)
            # The attached client gets a severed connection, no terminal event
            # — the accepted trade-off; it refetches on reconnect.
            del lines  # the attachment no longer matters
            with contextlib.suppress(Exception):
                await response.aclose()
    finally:
        await _drain_serve_task(server, serve_task, fake_openai)

    assert application.state.http.is_closed  # lifespan shutdown ran to the end
    assert hub.get(conversation_id) is None
    assert await count_messages(settings.data_dir, conversation_id) == 0
    db = await connect(db_path(settings.data_dir))
    try:
        cursor = await db.execute(
            "SELECT draft FROM conversations WHERE id = ?", (conversation_id,)
        )
        conversation = await cursor.fetchone()
        assert conversation is not None and conversation["draft"] == "stranded?"
    finally:
        await db.close()


async def test_sigterm_without_graceful_timeout_parks_behind_attached_client(
    tmp_path, fake_openai: PreflightGatedFake
) -> None:
    """Control for the test above (and the pre-fix behavior, pinned): with no
    graceful-shutdown timeout the same SIGTERM leaves shutdown parked behind
    the attached send — proving the connection genuinely holds it, so the
    fixed test cannot pass via an accidentally-detached client. Releasing the
    generation (not any timeout) is what lets the server exit, matching the
    audit's detached control."""
    settings = make_settings(tmp_path / "data")
    application = create_app(settings, transport=fake_openai.transport)
    server, serve_task, port = await _serve_app(
        application, timeout_graceful_shutdown=None
    )
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            await seed_model(application)
            conversation_id = await start_conversation(client)
            fake_openai.gate_after = 2
            fake_openai.script_stream(["Hel", "lo"])
            response, lines = await _attach_streaming_send(client, conversation_id, "held")

            server.should_exit = True  # SIGTERM's effect, as in the test above
            done, _ = await asyncio.wait({serve_task}, timeout=1.5)
            assert not done  # parked on the open connection
            assert not application.state.http.is_closed  # drain/close unreached

            fake_openai.gate.set()  # finish the generation; the connection closes
            await asyncio.wait_for(serve_task, timeout=10)
            del lines
            with contextlib.suppress(Exception):
                await response.aclose()
    finally:
        await _drain_serve_task(server, serve_task, fake_openai)

    assert application.state.http.is_closed
    # Released by COMPLETION: the reply persisted (user + assistant rows) —
    # nothing was cancelled or rolled back.
    assert await count_messages(settings.data_dir, conversation_id) == 2
