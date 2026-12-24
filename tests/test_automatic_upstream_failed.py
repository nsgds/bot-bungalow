"""An automatic answer whose stream ends in an error frame, or just ends, has no composer:
it ends as a failed automatic answer by the existing path — no reply row,
the question held ``failed:upstream_failed`` to answer by hand, the asker
told with the failure's own sentence, and the failure charged to the run
of replies."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from automatic_fixtures import (
    ASKED,
    FAILED,
    RoutedFake,
    automatic_app,
    chains,
    pieces,
    quiet,
    turn_rows,
)
from fake_openai import RAW_FRAME
from fastapi import FastAPI
from test_answering import ask
from test_messaging import garden
from test_tool_loop import bodies

App = tuple[FastAPI, httpx.AsyncClient]

ERROR_FRAME = {RAW_FRAME: {"error": {"message": "engine fell over", "code": "upstream_error"}}}


@pytest.fixture
def fake_openai() -> RoutedFake:
    return RoutedFake(models=["test-model"])


@pytest.fixture
async def automatic(
    tmp_path: Path, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[App]:
    async with automatic_app(tmp_path, fake_openai, monkeypatch) as running:
        yield running


def last_user(body: dict) -> str:
    return next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")


@pytest.mark.parametrize(
    ("deltas", "ending"),
    [
        (["half an ", ERROR_FRAME, "answer"], {}),
        (["half an "], {"finish_reason": None, "done_frame": False}),
    ],
    ids=["an_error_frame", "the_stream_just_ends"],
)
async def test_an_answer_cut_short_fails_the_automatic_answer(
    automatic: App, fake_openai: RoutedFake, deltas: list[Any], ending: dict[str, Any]
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    fake_openai.route(ASKED, deltas, **ending)
    fake_openai.route(FAILED, ["Going on."])
    await ask(client, fake_openai, planner, "#2", "Flaky?")
    await quiet(app)
    # Charged as every automatic failure is: the failed answer and the re-run.
    (chain,) = await chains(app)
    assert chain["used"] == 2
    request, notice = await pieces(app)
    assert (request["state"], request["hold"]) == ("queued", "failed:upstream_failed")
    assert (notice["reason"], notice["state"]) == ("failed:upstream_failed", "read")
    assert await turn_rows(app, researcher) == []
    told = next(b for b in bodies(fake_openai) if FAILED in last_user(b))
    assert (
        "couldn't answer — its model stopped with an error partway through its reply"
        in last_user(told)
    )
