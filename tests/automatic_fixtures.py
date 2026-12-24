"""Automatic replies through the real routes, the scheduler running: a fake
upstream whose scripts are routed by what a turn carries (its start row's
text, which every request of the turn ends on), an app with the scheduler
started and the person's grace short, and waits for the scheduler to go
quiet. Every scenario ends on the invariant: no delivered piece is left that
no turn will land or take back."""

import asyncio
import contextlib
from collections import deque
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import app_with
from fake_openai import FakeOpenAI, StreamDelta
from fastapi import FastAPI
from mail_fixtures import app_db, assert_app_has_no_stranded_mail
from test_files_upload import query
from test_tool_loop import wait_until

from bungalow import mail, turnrun
from bungalow import scheduler as scheduler_module
from bungalow.streamhub import hub

# The needles a turn's start row carries.
ASKED = "[Request R"  # a request turn
ANSWERED = "[Answer from chat"  # a re-run on an answer
FAILED = "couldn't answer"  # a re-run on a failure notice


class _Held(httpx.AsyncByteStream):
    """A stream that sends nothing, its headers aside, until ``hold`` is set."""

    def __init__(self, inner: httpx.AsyncByteStream, hold: asyncio.Event) -> None:
        self.inner = inner
        self.hold = hold

    async def __aiter__(self) -> AsyncIterator[bytes]:
        await self.hold.wait()
        async for chunk in self.inner:
            yield chunk


class RoutedFake(FakeOpenAI):
    """``route(needle, deltas)`` queues a stream for the next request whose
    last user message holds ``needle`` (tried in the order routed); other
    requests take the global queue (``script_stream``) as usual."""

    def __init__(self, models: list[str] | None = None) -> None:
        super().__init__(models)
        self.routes: list[tuple[str, deque[dict[str, Any]]]] = []

    def route(
        self,
        needle: str,
        deltas: Sequence[StreamDelta],
        finish_reason: str | None = "stop",
        **options: Any,
    ) -> None:
        """``options``: ``disconnect_after`` / ``timeout_after`` as for
        ``script_stream``, and ``hold``, an event the stream waits for
        before its first frame (the model prefilling)."""
        scripted = {"deltas": list(deltas), "finish_reason": finish_reason, **options}
        for known, queue in self.routes:
            if known == needle:
                queue.append(scripted)
                return
        self.routes.append((needle, deque([scripted])))

    def _stream_response(self, body: dict[str, Any]) -> httpx.Response:
        last = next(
            (
                m.get("content")
                for m in reversed(body.get("messages") or [])
                if m.get("role") == "user"
            ),
            "",
        )
        text = last if isinstance(last, str) else str(last)
        hold: asyncio.Event | None = None
        for needle, queue in self.routes:
            if queue and needle in text:
                scripted = dict(queue.popleft())
                hold = scripted.pop("hold", None)
                self._scripted_streams.appendleft(
                    {
                        "disconnect_after": None,
                        "timeout_after": None,
                        "completion_tokens": None,
                        "done_frame": True,
                        "first_delay_s": None,
                        **scripted,
                    }
                )
                break
        response = super()._stream_response(body)
        if hold is not None:
            assert isinstance(response.stream, httpx.AsyncByteStream)
            response.stream = _Held(response.stream, hold)
        return response


@contextlib.asynccontextmanager
async def automatic_app(
    tmp_path: Path, fake: RoutedFake, monkeypatch: pytest.MonkeyPatch, **overrides: Any
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    """The app with its scheduler running and the person's grace short;
    on the way out, quiet and holding no stranded mail."""
    monkeypatch.setattr(scheduler_module, "USER_FIRST_GRACE_S", 0.02)
    monkeypatch.setattr(scheduler_module, "RETRY_AFTER_S", 0.05)
    async with app_with(tmp_path, fake, automatic=True, **overrides) as (application, client):
        yield application, client
        await quiet(application)
        await assert_app_has_no_stranded_mail(application)


async def quiet(app: FastAPI, timeout: float = 5.0) -> None:
    """Until nothing automatic runs or waits to start (paused work aside)."""

    async def done() -> bool:
        if app.state.scheduler.running or hub.generations():
            return False
        conn = await app_db(app)
        try:
            return not await mail.ready(conn)
        finally:
            await conn.close()

    await wait_until(done, timeout)


async def pieces(app: FastAPI) -> list[dict[str, Any]]:
    columns = (
        "id, number, kind, state, hold, reason, sender_id, recipient_id, request_id, chain_id,"
        " delivered_in_message_id, text"
    )
    rows = await query(app, f"SELECT {columns} FROM mail ORDER BY number")
    keys = [key.strip() for key in columns.split(",")]
    return [dict(zip(keys, row, strict=True)) for row in rows]


async def chains(app: FastAPI) -> list[dict[str, Any]]:
    columns = "id, first_words, budget, used, requests, changes, changes_allowed, seconds, paused"
    rows = await query(app, f"SELECT {columns} FROM mail_chains ORDER BY created_at, rowid")
    keys = [key.strip() for key in columns.split(",")]
    return [dict(zip(keys, row, strict=True)) for row in rows]


async def turn_rows(app: FastAPI, chat: str) -> list[dict[str, Any]]:
    columns = "id, role, content, turn_id, origin, chain_id, tool_calls"
    rows = await query(
        app,
        f"SELECT {columns} FROM messages WHERE conversation_id = ? ORDER BY created_at, rowid",
        chat,
    )
    keys = [key.strip() for key in columns.split(",")]
    return [dict(zip(keys, row, strict=True)) for row in rows]


async def running_in(chat: str, timeout: float = 5.0) -> Any:
    """The automatic generation of ``chat`` once one runs."""
    await wait_until(
        lambda: (g := hub.get(chat)) is not None and not g.done and g.origin == "auto", timeout
    )
    return hub.get(chat)


async def settled_task(generation: Any) -> None:
    assert generation._task is not None
    await asyncio.wait({generation._task}, timeout=5.0)


class ParkedProbe:
    """Holds the availability probe of ``chat``'s next pre-flight (its
    automatic turn's, before anything is claimed) until ``release``; later
    probes go straight through."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, chat: str) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.parked = False
        real = turnrun.check_availability

        async def parked(app: Any, db: Any, conversation: Any) -> Any:
            if conversation["id"] == chat and not self.parked:
                self.parked = True
                self.entered.set()
                await self.release.wait()
            return await real(app, db, conversation)

        monkeypatch.setattr(turnrun, "check_availability", parked)
