"""Reading the activity feed's stream in-process: httpx's ASGITransport
buffers a response until the app finishes, and a feed never does, so
``FeedStream`` drives the ASGI app itself — the request, the response start,
each frame as it is sent — and disconnects on exit, as a closed tab does."""

import asyncio
import json
from typing import Any, Self

import httpx
from conftest import as_user
from fastapi import FastAPI

FEED = "/api/projects/activity/stream"
WAIT_S = 5.0


class FeedStream:
    def __init__(self, app: FastAPI, headers: dict[str, str], path: str = FEED) -> None:
        self.app = app
        self.path = path
        self.headers = headers
        self.status: int | None = None
        self.response_headers: dict[str, str] = {}
        self.ended = False
        self._messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._disconnect = asyncio.Event()
        self._requested = False
        self._buffer = ""
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": self.path,
            "raw_path": self.path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"testserver")]
            + [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in self.headers.items()],
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
        }

        async def receive() -> dict[str, Any]:
            if not self._requested:
                self._requested = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await self._disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            await self._messages.put(message)

        self._task = asyncio.create_task(self.app(scope, receive, send))
        start = await asyncio.wait_for(self._messages.get(), WAIT_S)
        assert start["type"] == "http.response.start", start
        self.status = start["status"]
        self.response_headers = {
            k.decode("latin-1"): v.decode("latin-1") for k, v in start.get("headers", [])
        }
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._disconnect.set()
        assert self._task is not None
        await asyncio.wait_for(self._task, WAIT_S)

    async def raw(self, timeout: float = WAIT_S) -> str:
        """The next whole frame's text (a ``: ping`` comment included), or
        "" once the response has ended."""
        while "\n\n" not in self._buffer:
            if self.ended:
                return ""
            message = await asyncio.wait_for(self._messages.get(), timeout)
            if message["type"] != "http.response.body":
                continue
            self._buffer += message.get("body", b"").decode()
            if not message.get("more_body", False):
                self.ended = True
        text, self._buffer = self._buffer.split("\n\n", 1)
        return text

    async def event(self, timeout: float = WAIT_S) -> dict[str, Any] | None:
        """The next event's data, pings skipped; None once ended."""
        while True:
            text = await self.raw(timeout)
            if not text:
                return None
            if text.startswith(":"):
                continue
            data = [line[len("data: ") :] for line in text.split("\n") if line.startswith("data: ")]
            event = json.loads(data[0])
            kind = [line for line in text.split("\n") if line.startswith("event: ")]
            assert kind == [f"event: {event['type']}"], text
            return event

    async def until(self, kind: str, timeout: float = WAIT_S, **match: Any) -> dict[str, Any]:
        """Skip to the next event of ``kind`` whose fields include ``match``."""
        while True:
            event = await self.event(timeout)
            assert event is not None, f"the feed ended before a {kind} event"
            if event["type"] == kind and all(event.get(k) == v for k, v in match.items()):
                return event

    async def body(self) -> str:
        """The rest of a response that ends (an error)."""
        text = ""
        while not self.ended:
            message = await asyncio.wait_for(self._messages.get(), WAIT_S)
            if message["type"] == "http.response.body":
                text += message.get("body", b"").decode()
                self.ended = not message.get("more_body", False)
        return self._buffer + text


def open_feed(app: FastAPI, uid: str = "alice") -> FeedStream:
    return FeedStream(app, as_user(uid))


async def first_response(app: FastAPI, path: str, headers: dict[str, str]) -> httpx.Response:
    """A GET of a streamed route as an ``httpx.Response``: an error's whole
    body, or a stream's first frame, then the disconnect."""
    async with FeedStream(app, headers, path) as stream:
        assert stream.status is not None
        text = await stream.body() if stream.status >= 400 else await stream.raw()
        return httpx.Response(stream.status, text=text, headers=stream.response_headers)
