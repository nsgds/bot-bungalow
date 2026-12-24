"""Each picture counts what it costs the chat's model: ``attachments.picture_cost``
— the wizard's measured figure, never below the fixed estimate (1,024 while
unmeasured, and for an unknown model) — in the estimate and ``prompt_size``,
the clamp, the meter, the send's fit check, compaction's plan, the tool
loop's room, and the upload and attach checks. A measured 3,700 moves each
of them; a measured 270 still counts as 1,024."""

import asyncio
import sqlite3
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from conftest import as_user, png_bytes, seed_model, upload_attachment
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from pdf_fixtures import simple_pdf
from test_files_upload import execute, new_project, query
from test_project_attach import VISION, attach, detail_of, upload
from test_tool_loop import call, project_chat
from test_tool_turns import wait_until

from bungalow import turnrun, upstream
from bungalow.attachments import IMAGE_TOKEN_ESTIMATE, picture_cost
from bungalow.routes import conversations as routes

MEASURED = 3700
EXTRA = MEASURED - IMAGE_TOKEN_ESTIMATE
IMAGE = {"type": "image_url", "image_url": {"url": ""}}


async def set_cost(app: FastAPI, cost: int | None) -> None:
    await execute(app, "UPDATE model_settings SET picture_tokens = ?", cost)


async def new_chat(client: httpx.AsyncClient) -> str:
    response = await client.post("/api/conversations", json=VISION, headers=as_user("alice"))
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def send(
    client: httpx.AsyncClient, conversation_id: str, content: str, ids: list[str] | None = None
) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": content, "attachment_ids": ids or [], "stream": False},
        headers=as_user("alice"),
    )


async def detail(client: httpx.AsyncClient, conversation_id: str) -> dict[str, Any]:
    response = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    assert response.status_code == 200, response.text
    return response.json()


# --- the figure and the pure estimates ------------------------------------------------


def test_the_cost_is_the_measured_figure_never_below_the_estimate() -> None:
    assert IMAGE_TOKEN_ESTIMATE == 1024
    assert picture_cost(None) == 1024  # no model known
    assert picture_cost({}) == 1024  # a row without the column
    assert picture_cost({"picture_tokens": None}) == 1024  # unmeasured
    for measured, counted in ((0, 1024), (270, 1024), (1024, 1024), (1025, 1025), (3700, 3700)):
        assert picture_cost({"picture_tokens": measured}) == counted
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT 8192 AS context_length").fetchone()
        assert picture_cost(row) == 1024  # a sqlite Row raises IndexError, not KeyError
        row = db.execute("SELECT 3700 AS picture_tokens").fetchone()
        assert picture_cost(row) == 3700


def test_the_estimate_and_prompt_size_charge_the_given_cost() -> None:
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "x" * 400}, IMAGE, IMAGE]},
        {"role": "assistant", "content": "y" * 40},
        {"role": "user", "content": [IMAGE]},
    ]
    assert upstream.est_prompt_tokens(messages) == 110 + 3 * 1024
    assert upstream.est_prompt_tokens(messages, picture_tokens=MEASURED) == 110 + 3 * MEASURED
    # Whole-payload path.
    assert upstream.prompt_size(messages, None, 50, picture_tokens=MEASURED) == (
        110 + 3 * MEASURED + 50
    )
    # Measured path: the tail after the latest reply carries a picture too, and
    # the whole estimate stays the floor.
    assert upstream.prompt_size(messages, 20_000, picture_tokens=MEASURED) == 20_000 + 10 + MEASURED
    assert upstream.prompt_size(messages, 100, picture_tokens=MEASURED) == 110 + 3 * MEASURED
    assert upstream.prompt_size(messages, 20_000) == 20_000 + 10 + 1024


@pytest.mark.parametrize(("cost", "counted"), [(None, 1024), (270, 1024), (MEASURED, MEASURED)])
def test_the_clamp_counts_the_rows_cost(cost: int | None, counted: int) -> None:
    """A caller that gives no size (the clamp's fallback) reckons each
    picture at the row's cost."""
    row = {
        "model": "m",
        "context_length": 8192,
        "max_output_tokens": 8000,
        "picture_tokens": cost,
    }
    messages = [{"role": "user", "content": [{"type": "text", "text": "look"}, IMAGE]}]
    body = upstream._request_body(
        {"output_cap_param": "max_tokens"}, row, messages, stream=True, reasoning_level=None
    )
    assert body["max_tokens"] == 8192 - (1 + counted) - upstream.CLAMP_MARGIN_TOKENS


# --- the meter and the fit check -------------------------------------------------------


async def test_the_meter_counts_each_picture_at_the_models_cost(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app, vision=True, context_length=65536, max_output_tokens=4096)
    fake_openai.stream_usage = False  # the estimate branch: every token is reckoned
    conversation_id = await new_chat(client)
    image = await upload_attachment(client, png_bytes(), filename="p.png")
    assert (await send(client, conversation_id, "look", [image["id"]])).status_code == 201

    async def added() -> int:
        context = (await detail(client, conversation_id))["context"]
        assert context["source"] == "estimate"
        return int(context["added_estimate"])

    unmeasured = await added()
    await set_cost(app, 270)
    assert await added() == unmeasured  # below the estimate: still 1,024
    await set_cost(app, 1024)
    assert await added() == unmeasured
    await set_cost(app, MEASURED)
    assert await added() == unmeasured + EXTRA
    # With usage the meter's floor is still the whole estimate at the cost.
    fake_openai.stream_usage = True
    await set_cost(app, None)
    assert (await send(client, conversation_id, "again")).status_code == 201
    context = (await detail(client, conversation_id))["context"]
    assert context["source"] == "usage"
    await set_cost(app, 50_000)
    raised = (await detail(client, conversation_id))["context"]
    assert raised["measured"] == context["measured"]
    assert raised["measured"] + raised["added_estimate"] >= 50_000


async def test_the_detail_serves_the_models_picture_cost(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app, vision=True)
    conversation_id = await new_chat(client)
    assert (await detail(client, conversation_id))["picture_tokens"] == IMAGE_TOKEN_ESTIMATE
    await set_cost(app, MEASURED)
    assert (await detail(client, conversation_id))["picture_tokens"] == MEASURED
    await set_cost(app, 270)
    assert (await detail(client, conversation_id))["picture_tokens"] == IMAGE_TOKEN_ESTIMATE


async def test_the_fit_check_counts_the_models_cost(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """Room 2,644 (3,000 − 356): an image fits at 1,024 and doesn't at 3,700."""
    await seed_model(app, vision=True, context_length=3000, max_output_tokens=100)
    conversation_id = await new_chat(client)
    image = await upload_attachment(client, png_bytes(), filename="p.png")
    await set_cost(app, MEASURED)
    response = await send(client, conversation_id, "look", [image["id"]])
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error"] == "context_overflow"
    assert response.json()["detail"]["estimate"] == 1 + MEASURED  # "look" // 4 and the picture
    assert response.json()["detail"]["room"] == 2644
    await set_cost(app, 270)
    assert (await send(client, conversation_id, "look", [image["id"]])).status_code == 201


# --- upload and attach ----------------------------------------------------------------


async def test_an_upload_counts_and_checks_the_models_cost(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app, vision=True, context_length=65536, max_output_tokens=4096)
    await set_cost(app, MEASURED)
    image = await upload_attachment(client, png_bytes(), filename="p.png")
    assert image["token_estimate"] == MEASURED
    stored = await query(app, "SELECT token_estimate FROM attachments WHERE id = ?", image["id"])
    assert stored == [(MEASURED,)]
    document = await upload_attachment(client, simple_pdf(2), filename="r.pdf")
    assert document["token_estimate"] == 2 * MEASURED
    pages = await query(
        app, "SELECT token_estimate FROM attachments WHERE source_id = ?", document["id"]
    )
    assert pages == [(MEASURED,), (MEASURED,)]
    text = await upload_attachment(client, b"x" * 400, filename="n.txt")
    assert text["token_estimate"] == 100  # text is not a picture
    await set_cost(app, 270)
    assert (await upload_attachment(client, png_bytes(), filename="q.png"))["token_estimate"] == (
        1024
    )
    # The window check at the model's cost: room 2,644.
    await execute(app, "UPDATE model_settings SET context_length = 3000, max_output_tokens = 100")
    await set_cost(app, MEASURED)
    response = await client.post(
        "/api/attachments",
        files={"file": ("p.png", png_bytes(), "application/octet-stream")},
        data={"endpoint_id": "ep-1", "model": "test-model"},
        headers={**as_user("alice"), "X-Bungalow-Upload": "1"},
    )
    assert response.status_code == 422, response.text
    assert "about 3700 tokens" in response.json()["detail"]
    await set_cost(app, None)
    assert (await upload_attachment(client, png_bytes(), filename="r.png"))["token_estimate"] == (
        1024
    )


async def test_an_attach_counts_and_checks_the_models_cost(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app, vision=True, context_length=65536, max_output_tokens=4096)
    await set_cost(app, MEASURED)
    project_id = await new_project(client)
    picture = await upload(client, project_id, png_bytes((40, 30)), "photo.png")
    document = await upload(client, project_id, simple_pdf(2), "report.pdf")
    response = await attach(client, project_id, picture)
    assert response.status_code == 201, response.text
    assert response.json()["token_estimate"] == MEASURED
    response = await attach(client, project_id, document)
    assert response.status_code == 201, response.text
    assert response.json()["token_estimate"] == 2 * MEASURED
    pages = await query(
        app,
        "SELECT token_estimate FROM attachments WHERE source_id = ?",
        response.json()["id"],
    )
    assert pages == [(MEASURED,), (MEASURED,)]
    # The window check at the model's cost: room 2,644, a picture of 3,700.
    await execute(app, "UPDATE model_settings SET context_length = 3000, max_output_tokens = 100")
    response = await attach(client, project_id, picture)
    assert response.status_code == 422
    assert detail_of(response)["error"] == "too_big_for_model"
    assert detail_of(response)["tokens"] == MEASURED
    # Counted pages are checked before any render.
    response = await attach(client, project_id, document)
    assert (detail_of(response)["error"], detail_of(response)["tokens"]) == (
        "too_big_for_model",
        2 * MEASURED,
    )
    await set_cost(app, 270)
    response = await attach(client, project_id, picture)
    assert response.status_code == 201 and response.json()["token_estimate"] == 1024


# --- compaction's plan -----------------------------------------------------------------


async def test_compactions_plan_counts_the_models_cost(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """Room 7,936 (16,384 − 8,448): two pictures in the kept tail leave the
    normal rung a summary budget at 1,024 each and none at 3,700, so the plan
    moves down the ladder."""
    await seed_model(app, vision=True, context_length=16384, max_output_tokens=8192)
    conversation_id = await new_chat(client)
    for content in ("q1", "q2"):
        assert (await send(client, conversation_id, content)).status_code == 201
    one = await upload_attachment(client, png_bytes(), filename="one.png")
    two = await upload_attachment(client, png_bytes(), filename="two.png")
    assert (await send(client, conversation_id, "q3", [one["id"], two["id"]])).status_code == 201
    assert (await send(client, conversation_id, "q4")).status_code == 201
    normal = (await detail(client, conversation_id))["compact"]
    assert normal["blocked"] is None and normal["kept_exchanges"] == 2
    await set_cost(app, MEASURED)
    moved = (await detail(client, conversation_id))["compact"]
    assert moved["blocked"] is None and moved["kept_exchanges"] < 2


# --- the tool loop's room --------------------------------------------------------------


async def test_the_tool_loops_room_counts_the_models_cost(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """Without usage every later request is reckoned whole. A step whose
    trace takes the room left after the first request, plus half a picture's
    difference, overflows at 3,700 a picture and fits at 1,024."""
    _, conversation_id = await project_chat(
        app, client, context_length=16384, max_output_tokens=4096
    )
    fake_openai.stream_usage = False
    await set_cost(app, MEASURED)
    room = 16384 - 4096 - upstream.CLAMP_MARGIN_TOKENS
    empty = (await detail(client, conversation_id))["context"]["added_estimate"]
    first = empty + len("look") // 4 + MEASURED  # the first request, reckoned whole
    trace = 4 * (room - first + EXTRA // 2)

    async def turn(cost: int | None) -> httpx.Response:
        await set_cost(app, None)  # the upload itself is checked at the model's cost
        image = await upload_attachment(client, png_bytes(), filename="p.png")
        await set_cost(app, cost)
        fake_openai.script_stream(
            [
                {"reasoning_content": "t" * trace},
                {"tool_calls": [call("list_files", {}, call_id="l")]},
            ],
            finish_reason="tool_calls",
        )
        fake_openai.script_stream(["done"])
        before = len(fake_openai.completion_bodies())
        response = await send(client, conversation_id, "look", [image["id"]])
        response.sent = len(fake_openai.completion_bodies()) - before  # type: ignore[attr-defined]
        return response

    over = await turn(MEASURED)
    assert over.status_code == 422, over.text
    assert over.json()["error"] == "out_of_room" and over.json()["steps"] == 1
    assert over.sent == 1  # type: ignore[attr-defined]
    fake_openai._scripted_streams.clear()
    fits = await turn(None)
    assert fits.status_code == 201, fits.text
    assert fits.sent == 2  # type: ignore[attr-defined]


async def test_a_flattened_tail_counts_the_models_cost(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """A chat whose model lost its tools reckons what follows its merged last
    reply from rows: a new turn's picture counts at the model's cost there
    too. The engine's count dominates, so the fit check reads the tail."""
    _, conversation_id = await project_chat(app, client)
    fake_openai.usage_extra = {"prompt_tokens": 20_000}
    fake_openai.script_stream(
        [{"tool_calls": [call("list_files", {}, call_id="c")]}], finish_reason="tool_calls"
    )
    fake_openai.script_stream(["the answer"])
    assert (await send(client, conversation_id, "list")).status_code == 201
    await execute(app, "UPDATE model_settings SET tools = 0")
    measured = (await detail(client, conversation_id))["context"]["measured"]
    context_length = measured + 2000 + 4096 + upstream.CLAMP_MARGIN_TOKENS
    await execute(app, "UPDATE model_settings SET context_length = ?", context_length)
    image = await upload_attachment(client, png_bytes(), filename="p.png")
    await set_cost(app, MEASURED)
    response = await send(client, conversation_id, "look", [image["id"]])
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["estimate"] > measured + MEASURED
    await set_cost(app, None)
    assert (await send(client, conversation_id, "look", [image["id"]])).status_code == 201


# --- every estimate of a chat with pictures ---------------------------------------------


def carries_pictures(messages: Any) -> bool:
    return any(
        isinstance(message.get("content"), list)
        and any(part.get("type") == "image_url" for part in message["content"])
        for message in messages or []
    )


async def test_every_estimate_of_a_chat_with_pictures_takes_its_models_cost(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route's calls into the estimator, recorded: whenever the messages
    carry a picture, the cost passed is the model's — the send's fit check,
    each later request of the loop, the meter and compaction's plan."""
    seen: list[tuple[str, int]] = []

    def spy(name: str, real: Callable[..., int]) -> Callable[..., int]:
        def wrapped(messages: Any, *args: Any, **kwargs: Any) -> int:
            if carries_pictures(messages):
                seen.append((name, kwargs.get("picture_tokens", IMAGE_TOKEN_ESTIMATE)))
            return real(messages, *args, **kwargs)

        return wrapped

    # The routes and the turn call through the module.
    assert routes.upstream is upstream and turnrun.upstream is upstream
    monkeypatch.setattr(upstream, "prompt_size", spy("prompt_size", upstream.prompt_size))
    monkeypatch.setattr(
        upstream, "est_prompt_tokens", spy("est_prompt_tokens", upstream.est_prompt_tokens)
    )
    _, conversation_id = await project_chat(app, client)
    await set_cost(app, MEASURED)
    image = await upload_attachment(client, png_bytes(), filename="p.png")
    fake_openai.script_stream(
        [{"tool_calls": [call("list_files", {}, call_id="a")]}], finish_reason="tool_calls"
    )
    fake_openai.script_stream(["done"])
    assert (await send(client, conversation_id, "look", [image["id"]])).status_code == 201
    # The fit check, then the second request (each estimating inside too).
    assert [name for name, _ in seen].count("prompt_size") == 2
    for content in ("q2", "q3"):
        assert (await send(client, conversation_id, content)).status_code == 201
    sent = len(seen)
    await detail(client, conversation_id)  # the meter and compaction's plan
    names = [name for name, _ in seen[sent:]]
    assert "prompt_size" in names and "est_prompt_tokens" in names
    # A chat that lost its tools, read while a send with a picture runs: the
    # running turn's first row follows the merged last reply, so the meter
    # and the plan reckon it in that reply's tail.
    fake_openai.script_stream(
        [{"tool_calls": [call("list_files", {}, call_id="b")]}], finish_reason="tool_calls"
    )
    fake_openai.script_stream(["listed"])
    assert (await send(client, conversation_id, "list again")).status_code == 201
    await execute(app, "UPDATE model_settings SET tools = 0")
    second = await upload_attachment(client, png_bytes(), filename="q.png")
    release = asyncio.Event()
    fake_openai.script_stream([release, "done"])
    requests = len(fake_openai.completion_bodies())
    running = asyncio.create_task(send(client, conversation_id, "again", [second["id"]]))
    try:
        await wait_until(lambda: len(fake_openai.completion_bodies()) > requests)
        before = len(seen)
        await detail(client, conversation_id)
        tails = seen[before:]
        assert tails and {cost for _, cost in tails} == {MEASURED}
    finally:
        release.set()
    assert (await running).status_code == 201
    assert {cost for _, cost in seen} == {MEASURED}
