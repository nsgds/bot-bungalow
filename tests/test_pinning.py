"""Pinning tests for backend code that was present and correct but that no
test executed — a review proved each gap by mutation, and the whole suite
stayed green. Each test here was verified to turn RED under that exact
mutation, temporarily reapplied:

- ``raise`` as the first statement of main.py's SPA handler.
- Removing ``and candidate.is_relative_to(root)`` — the static-file traversal
  guard. The test's vector is percent-encoded (``%2e%2e``) because clients,
  httpx included, dot-segment-normalize a literal ``..`` away before the
  request is sent — the encoded form is what actually reaches the guard.
- ``raise`` in place of each ``<think>`` parser branch the streaming matrix
  missed: reasoning buffered ahead of a
  ``</think>`` landing in the SAME delta, and a held partial close tag flushed
  when the stream ends inside a think block. The existing matrix always shreds
  tags across deltas, which is why neither branch ran.

The fifth gap (the blocks.ts frozen-wins guard) is frontend and is pinned in
the web suite.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fake_openai import FakeOpenAI
from test_upstream import MESSAGES, client_for, endpoint_row, model_row, relayed

from bungalow.config import Settings
from bungalow.main import create_app
from bungalow.upstream import chat_completion_stream

INDEX_HTML = "<!doctype html><title>bungalow index stand-in</title>\n"
ASSET_JS = "// bundle stand-in\n"
OUTSIDE_TEXT = "OUTSIDE-THE-DIST-ROOT\n"


@pytest.fixture
def dist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Stand-in dist dir (so the tests don't depend on web/dist being built)
    with a bait file one level ABOVE it for the traversal test."""
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(INDEX_HTML)
    (dist / "app.js").write_text(ASSET_JS)
    (tmp_path / "outside.txt").write_text(OUTSIDE_TEXT)
    monkeypatch.setattr("bungalow.main._static_dir", lambda: dist)
    return dist


@pytest.fixture
async def spa_client(dist: Path, settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    application = create_app(settings)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            yield c


# --- the SPA handler (a review found no test ever invoked it) ---


async def test_spa_serves_index_for_non_api_paths(spa_client: httpx.AsyncClient) -> None:
    # The M3 client routes are among these: a reload on a deep link is served
    # by this fallback, with nothing route-specific server-side.
    for path in ("/", "/some/client/route", "/c/x", "/settings", "/admin", "/admin/endpoints/x"):
        response = await spa_client.get(path)
        assert response.status_code == 200, path
        assert response.text == INDEX_HTML, path


async def test_spa_serves_real_asset_bytes(spa_client: httpx.AsyncClient) -> None:
    response = await spa_client.get("/app.js")
    assert response.status_code == 200
    assert response.text == ASSET_JS


async def test_spa_keeps_unmatched_api_paths_404(spa_client: httpx.AsyncClient) -> None:
    # The handler's api/ guard clause: an unmatched /api path must never fall
    # through to index.html (the client would parse HTML as JSON).
    response = await spa_client.get("/api/definitely-not-a-route")
    assert response.status_code == 404


# --- the traversal guard (unpinned until a review noticed) ---


async def test_spa_traversal_guard_never_serves_outside_dist_root(
    spa_client: httpx.AsyncClient, dist: Path
) -> None:
    """The audit's mutation — dropping ``candidate.is_relative_to(root)`` —
    makes this request serve the bait file; the guard makes it fall through to
    index.html instead."""
    # Control against vacuous green: the vector must resolve to a real file
    # that genuinely escapes the root, or the guard is never exercised.
    escaped = (dist / ".." / "outside.txt").resolve()
    assert escaped.is_file()
    assert not escaped.is_relative_to(dist.resolve())

    response = await spa_client.get("/%2e%2e/outside.txt")
    assert response.status_code == 200
    assert OUTSIDE_TEXT not in response.text
    assert response.text == INDEX_HTML


# --- the two unexecuted <think> parser branches ---


async def collect_stream(fake: FakeOpenAI) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    async with client_for(fake.transport) as client:
        async for event in chat_completion_stream(
            endpoint_row(),
            model_row(),
            MESSAGES,
            client=client,
        ):
            events.append(event)
    return relayed(events)


async def test_stream_whole_think_block_in_one_delta(fake_openai: FakeOpenAI) -> None:
    # audit :414 — reasoning text and its </think> arrive in the SAME delta,
    # so the close-tag branch itself must emit the buffered reasoning.
    fake_openai.script_stream(["<think>plan</think>answer"])
    events = await collect_stream(fake_openai)
    assert events == [
        {"type": "reasoning", "text": "plan"},
        {"type": "content", "text": "answer"},
        {
            "type": "done",
            "content": "answer",
            "reasoning": "plan",
            "finish_reason": "stop",
            "prompt_tokens": 1,
        },
    ]


async def test_stream_end_inside_think_flushes_held_partial_close_tag(
    fake_openai: FakeOpenAI,
) -> None:
    # audit :421 — the stream dies inside a think block with a held partial
    # </think> prefix. finish() must flush the held text as reasoning (it was
    # never a tag), matching split_reasoning's unclosed-block rule.
    fake_openai.script_stream(["<think>half a thought ", "</thi"])
    events = await collect_stream(fake_openai)
    assert events == [
        {"type": "reasoning", "text": "half a thought "},
        {"type": "reasoning", "text": "</thi"},
        {
            "type": "done",
            "content": "",
            "reasoning": "half a thought </thi",
            "finish_reason": "stop",
            "prompt_tokens": 1,
        },
    ]
