"""In-process OpenAI-compatible fake endpoint, served via httpx.MockTransport.

Pass ``fake.transport`` to ``create_app(..., transport=...)`` and every
upstream call the app makes lands here. Routing is by URL path suffix only, so
any configured base_url matches — assert on ``fake.requests`` to check which
base_url/headers were actually sent.
"""

import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx

# A scripted streaming delta: a plain str (shorthand for a content delta —
# inline <think> text goes through here), a dict of raw delta fields, e.g.
# {"content": ...}, {"reasoning_content": ...}, {"reasoning": ...} — or an
# asyncio.Event: the stream PAUSES there until the event is set (emits
# nothing). That is the hanging-upstream hook the M1.5 cancel tests need: a
# generation provably parked mid-stream until the test cancels or releases it.
StreamDelta = str | dict[str, Any] | asyncio.Event


class _SSEStream(httpx.AsyncByteStream):
    """SSE chunk iterator with an optional mid-stream failure: after
    ``fail_after`` emitted chunks the transport raises ``fail_exc`` the way a
    real transport does mid-read, not as an HTTP error status — ReadError
    models a vanished engine, ReadTimeout the idle-gap watchdog expiring.
    An ``asyncio.Event`` entry in ``chunks`` is awaited, not emitted (and
    does not count toward ``fail_after``)."""

    def __init__(
        self,
        chunks: list[bytes | asyncio.Event],
        fail_after: int | None,
        fail_exc: type[httpx.TransportError] = httpx.ReadError,
    ) -> None:
        self._chunks = chunks
        self._fail_after = fail_after
        self._fail_exc = fail_exc

    async def __aiter__(self) -> AsyncIterator[bytes]:
        emitted = 0
        for chunk in self._chunks:
            if isinstance(chunk, asyncio.Event):
                await chunk.wait()
                continue
            if self._fail_after is not None and emitted >= self._fail_after:
                raise self._fail_exc("scripted mid-stream failure")
            yield chunk
            emitted += 1


class FakeOpenAI:
    """Configurable fake: a models list, scripted completions and streams, and
    togglable failure modes (``down`` raises a connect error for every
    request; ``fail_status`` makes /v1/chat/completions answer 404/503/...,
    streamed requests included — real engines reject BEFORE streaming)."""

    def __init__(self, models: list[str] | None = None) -> None:
        self.models: list[str] = list(models or [])
        self.down: bool = False
        self.fail_status: int | None = None
        self.requests: list[httpx.Request] = []
        self._scripted: deque[dict[str, str]] = deque()
        self._scripted_streams: deque[dict[str, Any]] = deque()

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def script(self, content: str, finish_reason: str = "stop") -> None:
        """Queue the next NON-streaming completion. Unscripted requests get
        content 'ok'."""
        self._scripted.append({"content": content, "finish_reason": finish_reason})

    def script_stream(
        self,
        deltas: Sequence[StreamDelta],
        finish_reason: str = "stop",
        *,
        disconnect_after: int | None = None,
        timeout_after: int | None = None,
    ) -> None:
        """Queue the next STREAMED completion (a ``stream: true`` request).

        Each delta becomes one SSE ``data:`` chunk carrying it under
        ``choices[0].delta``; an ``asyncio.Event`` delta instead PAUSES the
        stream (mid-stream, before the next chunk) until the test sets it —
        the hanging-upstream hook for cancel tests. The wire shape mirrors
        real engines: a leading role-only chunk, then the deltas, then an
        empty-delta chunk carrying ``finish_reason``, then ``data: [DONE]``.
        ``disconnect_after=N`` kills the transport after N whole SSE chunks
        (0 = before anything arrives; the role chunk counts, Event pauses do
        not) — the mid-stream-disconnect failure mode. ``timeout_after=N`` is
        its idle-gap twin: an ``httpx.ReadTimeout`` instead, the way the
        client's read timeout fires between chunks. Unscripted streamed
        requests get a single content delta 'ok'.
        """
        self._scripted_streams.append(
            {
                "deltas": list(deltas),
                "finish_reason": finish_reason,
                "disconnect_after": disconnect_after,
                "timeout_after": timeout_after,
            }
        )

    def last_body(self) -> dict[str, Any]:
        """JSON body of the most recent recorded request."""
        return json.loads(self.requests[-1].content.decode())

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("fake endpoint is down", request=request)
        path = request.url.path
        if request.method == "GET" and path.endswith("/v1/models"):
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [{"id": m, "object": "model"} for m in self.models],
                },
            )
        if request.method == "POST" and path.endswith("/v1/chat/completions"):
            if self.fail_status is not None:
                return httpx.Response(
                    self.fail_status, json={"error": {"message": "scripted failure"}}
                )
            body = json.loads(request.content.decode())
            if body.get("stream"):
                return self._stream_response(body)
            return self._completion_response(body)
        return httpx.Response(404, json={"error": {"message": "no such fake route"}})

    def _completion_response(self, body: dict[str, Any]) -> httpx.Response:
        turn = (
            self._scripted.popleft()
            if self._scripted
            else {"content": "ok", "finish_reason": "stop"}
        )
        prompt_chars = sum(len(str(m.get("content", ""))) for m in body.get("messages", []))
        completion_tokens = max(1, len(turn["content"]) // 4)
        prompt_tokens = max(1, prompt_chars // 4)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-fake",
                "object": "chat.completion",
                "model": body.get("model", "fake"),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": turn["content"]},
                        "finish_reason": turn["finish_reason"],
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            },
        )

    def _stream_response(self, body: dict[str, Any]) -> httpx.Response:
        scripted = (
            self._scripted_streams.popleft()
            if self._scripted_streams
            else {"deltas": ["ok"], "finish_reason": "stop", "disconnect_after": None}
        )

        def chunk(payload: dict[str, Any]) -> bytes:
            frame = {
                "id": "chatcmpl-fake",
                "object": "chat.completion.chunk",
                "model": body.get("model", "fake"),
                "choices": [{"index": 0, **payload}],
            }
            return b"data: " + json.dumps(frame).encode() + b"\n\n"

        chunks: list[bytes | asyncio.Event] = [
            chunk({"delta": {"role": "assistant"}, "finish_reason": None})
        ]
        for delta in scripted["deltas"]:
            if isinstance(delta, asyncio.Event):
                chunks.append(delta)
                continue
            fields = {"content": delta} if isinstance(delta, str) else delta
            chunks.append(chunk({"delta": fields, "finish_reason": None}))
        chunks.append(chunk({"delta": {}, "finish_reason": scripted["finish_reason"]}))
        # No usage chunk: usage only ever arrives when stream_options asks
        # for it, and M1 never sends stream_options (usage capture is M4).
        chunks.append(b"data: [DONE]\n\n")
        fail_after, fail_exc = scripted["disconnect_after"], httpx.ReadError
        if scripted.get("timeout_after") is not None:
            fail_after, fail_exc = scripted["timeout_after"], httpx.ReadTimeout
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_SSEStream(chunks, fail_after, fail_exc),
        )
