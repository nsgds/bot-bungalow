"""Replies near the end of the window, and replies whose stream just ends:
what was written is kept wherever it can be. An engine that counts more
tokens than the estimate refuses a request with the reply's own writes in
it, which then goes once more with stand-ins; a stream closed without a
finish reason or ``[DONE]`` is a reply cut off, stored and marked
(an automatic one fails: test_automatic_upstream_failed.py); and a quiet stream pings."""

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import as_user
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_files_upload import query
from test_streaming_routes import GatedFake
from test_tool_loop import answer, bodies, call, draft_of, project_chat, rows, send, sse, step

from bungalow import upstream
from bungalow.routes import conversations
from bungalow.turnrun import STORED_FINISH_REASONS
from bungalow.upstream import est_prompt_tokens

WINDOW, CAP = 32768, 8192


def dense(fake: FakeOpenAI, times: float, *, named: bool = True) -> list[tuple[int, bool, bool]]:
    """An engine counting ``times`` the estimate, refusing what then doesn't
    fit (``named``: saying why, as llama.cpp does and vLLM does not); per
    request: its count, whether it held a write whole, refused."""
    log = []

    def count(body: dict[str, Any]) -> int:
        offered = len(json.dumps(body["tools"], sort_keys=True)) // 4 if body.get("tools") else 0
        return int(est_prompt_tokens(body["messages"]) * times) + offered

    def refuse(body: dict[str, Any]) -> Any:
        whole = any(
            len(made["function"]["arguments"]) > 3000
            for message in body["messages"]
            for made in message.get("tool_calls") or ()
        )
        refused = count(body) + body["max_tokens"] > WINDOW
        log.append((count(body), whole, refused))
        if refused:
            code = "context_length_exceeded" if named else 400
            return 400, {"error": {"message": "too long", "code": code}}
        return None

    fake._prompt_tokens = count  # type: ignore[method-assign]
    fake.reject_when = refuse
    return log


def writes(fake: FakeOpenAI, parts: int) -> None:
    for part in range(parts):
        text = "".join(f"{part},{n:04d},{n * 37 % 9973},{n * 91 % 9973}\n" for n in range(380))
        made = call("write_file", {"path": f"f{part}.csv", "content": text}, call_id=f"w{part}")
        step(fake, made)
    answer(fake, "written")


async def files(app: FastAPI) -> int:
    names = await query(app, "SELECT name FROM project_entries WHERE name LIKE 'f%.csv'")
    return len(names)


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("times", [1.0, 1.3, 1.6, 2.0, 3.0])
async def test_a_reply_that_writes_many_files_keeps_them_whatever_the_engine_counts(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, times: float, named: bool
) -> None:
    _, chat = await project_chat(app, client, context_length=WINDOW, max_output_tokens=CAP)
    log = dense(fake_openai, times, named=named)
    writes(fake_openai, 16)
    response = await send(client, chat, "all of them")
    assert response.status_code == 201, response.text
    assert response.json()["assistant_message"]["content"] == "written"
    assert await files(app) == 16
    # Whole until it doesn't fit, then never again; refused once at most.
    held = [whole for _, whole, _ in log]
    turned = held.index(False, 1)
    assert not any(held[turned:])
    assert sum(refused for _, _, refused in log) <= 1


async def test_refused_with_stand_ins_too_it_ends_once_and_says_what_it_wrote(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, chat = await project_chat(app, client, context_length=WINDOW, max_output_tokens=CAP)
    writes(fake_openai, 3)
    asked = []

    def refuse(body: dict[str, Any]) -> Any:
        asked.append(len(body["messages"]))
        if len(asked) > 2:
            return 400, {"error": {"message": "too long", "code": "context_length_exceeded"}}
        return None

    fake_openai.reject_when = refuse
    response = await send(client, chat, "all of them")
    body = response.json()
    assert (response.status_code, body["error"], body["steps"]) == (422, "out_of_room", 2)
    assert body["only_wrote"] is True
    assert "what it wrote didn't fit in this chat" in body["detail"]
    assert len(asked) == 4  # the third request, and once more in the smaller shape
    assert await files(app) == 0
    assert await draft_of(app, chat) == "all of them"


async def test_a_reply_that_only_read_is_not_asked_again(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, chat = await project_chat(app, client)
    step(fake_openai, call("read_file", {"path": "notes/plan.md"}, call_id="r1"))
    answer(fake_openai, "never")
    fake_openai.reject_when = lambda body: (
        (400, {"error": {"message": "too long", "code": "context_length_exceeded"}})
        if len(body["messages"]) > 2
        else None
    )
    body = (await send(client, chat, "read it")).json()
    assert body["error"] == "out_of_room" and "only_wrote" not in body
    assert "what it read didn't fit" in body["detail"]
    assert len(bodies(fake_openai)) == 2


# --- a stream that just ends -------------------------------------------------


def cut_answer(fake: FakeOpenAI, text: str) -> None:
    answer(fake, text, finish_reason=None, done_frame=False)


@pytest.mark.parametrize("stream", [True, False])
async def test_an_answer_whose_stream_just_ends_is_kept_and_marked(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, stream: bool
) -> None:
    _, chat = await project_chat(app, client)
    cut_answer(fake_openai, "The first half of")
    response = await send(client, chat, "tell me", stream=stream)
    if stream:
        assert sse(response)[-1]["finish_reason"] == upstream.CUT
    else:
        assert response.json()["assistant_message"]["finish_reason"] == upstream.CUT
    detail = (await client.get(f"/api/conversations/{chat}", headers=as_user("alice"))).json()
    last = detail["messages"][-1]
    assert (last["content"], last["finish_reason"]) == ("The first half of", "cut")
    # A fork keeps the mark, as a length cut's.
    made = await client.post(
        f"/api/conversations/{chat}/fork",
        json={"at_message_id": last["id"], "endpoint_id": "ep-1", "model": "test-model"},
        headers=as_user("alice"),
    )
    assert made.status_code == 201, made.text
    copy = await client.get(f"/api/conversations/{made.json()['id']}", headers=as_user("alice"))
    assert copy.json()["messages"][-1]["finish_reason"] == "cut"


@pytest.mark.parametrize(("finish", "done"), [(None, True), ("stop", False), ("stop", True)])
async def test_control_done_or_a_finish_reason_is_a_whole_reply(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    finish: str | None,
    done: bool,
) -> None:
    _, chat = await project_chat(app, client)
    answer(fake_openai, "All of it.", finish_reason=finish, done_frame=done)
    assert (await send(client, chat)).json()["assistant_message"]["finish_reason"] == "stop"


async def test_a_stream_that_ends_before_any_text_fails(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, chat = await project_chat(app, client)
    fake_openai.script_stream([], finish_reason=None, done_frame=False)
    response = await send(client, chat, "tell me")
    assert response.status_code == 502, response.text
    assert await rows(app, chat) == []
    assert await draft_of(app, chat) == "tell me"


async def test_cut_after_a_step_that_wrote_the_file_stays(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, chat = await project_chat(app, client)
    step(fake_openai, call("write_file", {"path": "f1.csv", "content": "a,b\n"}, call_id="w1"))
    step(
        fake_openai,
        call("write_file", {"path": "f2.csv", "content": "c,d\n"}, call_id="w2"),
        text="Now the second",
        finish_reason=None,
        done_frame=False,
    )
    response = await send(client, chat, "both")
    assert response.status_code == 201, response.text
    told = response.json()["assistant_message"]
    assert (told["content"], told["finish_reason"]) == ("Now the second", "cut")
    assert await files(app) == 1  # the call it was in the middle of never ran
    assert [row["role"] for row in await rows(app, chat)] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]


# --- the quiet stream, the look a returning page takes -----------------------


async def test_a_quiet_stream_pings_and_loses_nothing(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(conversations, "PING_S", 0.05)
    fake = GatedFake(models=["test-model"])
    app.state.http = upstream.make_client(app.state.settings, transport=fake.transport)
    _, chat = await project_chat(app, client)
    gate = asyncio.Event()
    fake.script_stream(["one", gate, " two", " three"])
    sending = asyncio.create_task(send(client, chat, "go", stream=True))
    await asyncio.sleep(0.4)
    gate.set()
    response = await sending
    assert response.text.count(": ping\n\n") >= 2
    events = sse(response)
    assert "".join(e["text"] for e in events if e["type"] == "content") == "one two three"
    assert events[-1]["type"] == "done"
    assert response.text.startswith(": ping\n\n")
    ids = [int(line.rsplit(":", 1)[1]) for line in response.text.splitlines() if line[:3] == "id:"]
    assert ids == list(range(len(ids)))


async def test_the_draft_read_names_the_last_message(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, chat = await project_chat(app, client)
    url = f"/api/conversations/{chat}/draft"
    assert (await client.get(url, headers=as_user("alice"))).json()["latest"] is None
    answer(fake_openai, "yes")
    told = (await send(client, chat)).json()["assistant_message"]["id"]
    found = (await client.get(url, headers=as_user("alice"))).json()
    assert found == {"draft": None, "latest": told}


def test_the_stored_finish_reasons_are_the_ones_the_page_words() -> None:
    page = (Path(__file__).parent.parent / "web/src/lib/ChatView.svelte").read_text()
    for reason in STORED_FINISH_REASONS:
        assert f'finishReasons[message.id] === "{reason}"' in page
