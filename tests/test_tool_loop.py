"""The tool loop inside a send's generation: steps (a step is a request that
called tools) committed as they run with the barrier at the final answer,
replayable arguments against a strict engine, the per-step maximum, the
loop guard, the step limit and the two markers, the result allocation, the
pre-step fit and gate, coalesced deltas, Project Mode going off between
steps, every early end removing the whole turn with its reason (streamed
and buffered), Stop at every point, the history a step replays (structured,
in-turn traces, flattened when the model lost its tools), the meter's
adjust rule, compaction over tool turns, and logs that carry metadata
only."""

import asyncio
import json
import logging
import string
import threading
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from conftest import as_admin, as_user, seed_model, set_project_mode
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_files_upload import execute, new_project, query
from test_project_attach import JSON, chat, folder, upload

from bungalow import compaction, filestore, sendgate, toolloop, tools, turnrun, upstream
from bungalow.streamhub import Generation, hub

ALICE = as_user("alice") | JSON
PLAN = "".join(f"plan line {n}\n" for n in range(1, 41))


def call(
    name: str, arguments: Any = None, *, index: int = 0, call_id: str | None = None
) -> dict[str, Any]:
    """One streamed tool-call delta; ``arguments`` a dict (serialised) or a
    raw string."""
    text = arguments if isinstance(arguments, str) else json.dumps(arguments or {})
    delta: dict[str, Any] = {
        "index": index,
        "type": "function",
        "function": {"name": name, "arguments": text},
    }
    if call_id is not None:
        delta["id"] = call_id
    return delta


def step(fake: FakeOpenAI, *calls: dict[str, Any], text: str = "", **kwargs: Any) -> None:
    """Script one step: optional in-between text, then its calls."""
    deltas: list[Any] = [text] if text else []
    deltas.append({"tool_calls": list(calls)})
    kwargs.setdefault("finish_reason", "tool_calls")
    fake.script_stream(deltas, **kwargs)


def answer(fake: FakeOpenAI, text: str = "the answer", **kwargs: Any) -> None:
    fake.script_stream([text], **kwargs)


async def project_chat(
    app: FastAPI,
    client: httpx.AsyncClient,
    *,
    files: dict[str, bytes] | None = None,
    context_length: int = 65536,
    max_output_tokens: int = 4096,
    **seed: Any,
) -> tuple[str, str]:
    """A project with ``files`` (``folder/name`` paths) and a chat in it on a
    model offered the tools; returns (project id, conversation id)."""
    await seed_model(
        app, vision=True, context_length=context_length, max_output_tokens=max_output_tokens, **seed
    )
    await execute(app, "UPDATE model_settings SET tools = 1")
    project_id = await new_project(client)
    folders: dict[str, str] = {}
    for path, data in (files if files is not None else {"notes/plan.md": PLAN.encode()}).items():
        *parents, name = path.split("/")
        parent: str | None = None
        for depth in range(len(parents)):
            key = "/".join(parents[: depth + 1])
            if key not in folders:
                folders[key] = await folder(client, project_id, parents[depth], parent)
            parent = folders[key]
        await upload(client, project_id, data, name, folder_id=parent)
    return project_id, await chat(client, project_id)


async def send(
    client: httpx.AsyncClient, conversation_id: str, content: str = "read my plan", **body: Any
) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": content, **body},
        headers=as_user("alice"),
    )


def sse(response: httpx.Response) -> list[dict[str, Any]]:
    return [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]


ROW_COLUMNS = (
    "id, role, content, turn_id, tool_calls, tool_call_id, tool_name, tool_status,"
    " tool_summary, tools_hash, tools_est, reasoning, prompt_tokens, created_at"
)


async def rows(app: FastAPI, conversation_id: str) -> list[dict[str, Any]]:
    found = await query(
        app,
        f"SELECT {ROW_COLUMNS} FROM messages WHERE conversation_id = ? ORDER BY created_at, rowid",
        conversation_id,
    )
    keys = [column.strip() for column in ROW_COLUMNS.split(",")]
    return [dict(zip(keys, row, strict=True)) for row in found]


async def draft_of(app: FastAPI, conversation_id: str) -> str | None:
    return (await query(app, "SELECT draft FROM conversations WHERE id = ?", conversation_id))[0][0]


def bodies(fake: FakeOpenAI) -> list[dict[str, Any]]:
    return fake.completion_bodies()


@pytest.fixture
def spy_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The names of the calls ``tools.run_call`` actually ran."""
    ran: list[str] = []
    real = tools.run_call

    async def spy(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        ran.append(step_call.name)
        return await real(ctx, step_call, **kwargs)

    monkeypatch.setattr(tools, "run_call", spy)
    return ran


async def wait_until(check: Callable[[], Awaitable[bool] | bool], timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        result = check()
        if isinstance(result, Awaitable):
            result = await result
        if result:
            return
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition never held")
        await asyncio.sleep(0.01)


# --- one step, several, and what they write -----------------------------------------------


async def test_one_step_then_the_answer(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    fake_openai.strict_replay = True
    step(
        fake_openai, call("read_file", {"path": "notes/plan.md"}, call_id="c1"), text="Let me look."
    )
    answer(fake_openai, "Line 1 says plan line 1.")
    response = await send(client, conversation_id)
    assert response.status_code == 201, response.text
    body = response.json()
    user, final = body["user_message"], body["assistant_message"]
    assert body["turn_id"] == user["id"]
    assert final["content"] == "Line 1 says plan line 1."
    assert [m["role"] for m in body["step_messages"]] == ["assistant", "tool"]
    step_row, tool_row = body["step_messages"]
    assert step_row["tool_calls"] == [
        {"id": "c1", "name": "read_file", "arguments": '{"path": "notes/plan.md"}'}
    ]
    assert step_row["content"] == "Let me look."
    assert (tool_row["tool_call_id"], tool_row["tool_name"], tool_row["tool_status"]) == (
        "c1",
        "read_file",
        "ok",
    )
    assert tool_row["tool_summary"].startswith("Read notes/plan.md")
    assert "plan line 40" in tool_row["content"]
    assert tool_row["content_chars"] == len(tool_row["content"])
    assert "tools_hash" not in step_row and "tools_hash" not in final
    stored = await rows(app, conversation_id)
    assert [row["role"] for row in stored] == ["user", "assistant", "tool", "assistant"]
    assert {row["turn_id"] for row in stored} == {user["id"]}
    # The endpoint reports usage: the write tools come with the reads.
    offered = tools.definitions(writes=True)
    for row in stored[1:]:
        if row["role"] == "assistant":
            assert row["tools_hash"] == tools.tools_hash(offered)
            assert row["tools_est"] == tools.est_tools_tokens(offered)
            assert row["prompt_tokens"] is not None
    first, second = bodies(fake_openai)
    assert first["tools"] == second["tools"] == json.loads(json.dumps(offered, sort_keys=True))
    assert "tool_choice" not in first and "parallel_tool_calls" not in first
    assert second["messages"][-2] == {
        "role": "assistant",
        "content": "Let me look.",
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path": "notes/plan.md"}'},
            }
        ],
    }
    assert second["messages"][-1]["role"] == "tool"
    assert second["messages"][-1]["tool_call_id"] == "c1"
    assert second["messages"][-1]["name"] == "read_file"
    assert second["messages"][-1]["content"] == stored[2]["content"]
    # The detail after it: the whole turn, the tool row clipped like any.
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant", "tool", "assistant"]
    assert detail["tools"] == offered
    assert detail["tools_changed"] is None


async def test_the_buffered_steps_clip_a_long_result_like_the_detail(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    big = "".join(f"a long line of the plan, number {n:04}\n" for n in range(300))
    _, conversation_id = await project_chat(app, client, files={"notes/big.md": big.encode()})
    step(fake_openai, call("read_file", {"path": "notes/big.md"}, call_id="b1"))
    answer(fake_openai, "read it")
    response = await send(client, conversation_id, stream=False)
    assert response.status_code == 201, response.text
    full = next(row for row in await rows(app, conversation_id) if row["role"] == "tool")
    assert len(full["content"]) > tools.TOOL_PREVIEW_CHARS
    wired = next(m for m in response.json()["step_messages"] if m["role"] == "tool")
    assert wired["content"] == full["content"][: tools.TOOL_PREVIEW_CHARS]
    assert wired["content_chars"] == len(full["content"])


async def test_steps_stream_their_events_in_order(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    step(fake_openai, call("list_files", {}, call_id="c1"))
    step(fake_openai, call("read_file", {"path": "notes/plan.md"}, call_id="c2"))
    answer(fake_openai, "done")
    response = await send(client, conversation_id, stream=True)
    events = sse(response)
    assert [e["type"] for e in events] == [
        "tool_call",
        "tool_result",
        "step",
        "tool_call",
        "tool_result",
        "step",
        "content",
        "done",
    ]
    stored = await rows(app, conversation_id)
    tool_ids = [row["id"] for row in stored if row["role"] == "tool"]
    assert events[0] == {
        "type": "tool_call",
        "step": 1,
        "index": 0,
        "call_id": "c1",
        "name": "list_files",
        "summary": "Listing the project's files",
    }
    assert events[1]["type"] == "tool_result" and events[1]["row_id"] == tool_ids[0]
    assert events[1]["ok"] is True and events[1]["step"] == 1
    assert events[1]["summary"].startswith("Listed")
    assert events[2] == {"type": "step", "n": 1, "limit": 20}
    assert events[3]["summary"] == "Reading notes/plan.md"
    assert events[4]["row_id"] == tool_ids[1] and events[4]["step"] == 2
    assert events[5] == {"type": "step", "n": 2, "limit": 20}
    assert events[-1]["steps"] == 2 and events[-1]["turn_id"] == stored[0]["id"]
    # Nothing but the summary and the ids rides the buffer.
    for event in events[:6]:
        assert not {"arguments", "content", "result"} & set(event)


# --- the per-step maximum and error results ---------------------------------------------


async def test_calls_past_the_per_step_maximum_are_answered_not_run(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, spy_calls: list[str]
) -> None:
    _, conversation_id = await project_chat(app, client)
    fake_openai.strict_replay = True
    many = [
        call("read_file", {"path": "notes/plan.md", "offset": n + 1}, index=n, call_id=f"c{n}")
        for n in range(tools.STEP_CALLS_MAX + 2)
    ]
    step(fake_openai, *many)
    answer(fake_openai)
    response = await send(client, conversation_id)
    assert response.status_code == 201, response.text
    assert len(spy_calls) == tools.STEP_CALLS_MAX
    results = [row for row in await rows(app, conversation_id) if row["role"] == "tool"]
    assert [row["tool_call_id"] for row in results] == [f"c{n}" for n in range(10)]
    assert [row["tool_status"] for row in results[-2:]] == ["error", "error"]
    assert all(row["content"].startswith(tools.NOT_RUN_TEXT) for row in results[-2:])
    # Every call answered: the strict engine took the replay.
    replay = bodies(fake_openai)[1]["messages"]
    assert sum(1 for m in replay if m["role"] == "tool") == 10


async def test_bad_calls_are_error_results_and_the_next_step_replays_cleanly(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, spy_calls: list[str]
) -> None:
    _, conversation_id = await project_chat(app, client)
    fake_openai.strict_replay = True
    oversize = '{"path": "' + "x" * (upstream.TOOL_ARGUMENTS_MAX_CHARS + 10) + '"}'
    step(
        fake_openai,
        call("zq_no_such_tool", {}, index=0, call_id="a"),
        call("read_file", '{"pa', index=1, call_id="b"),
        call("read_file", "[1]", index=2, call_id="c"),
        call("read_file", "", index=3, call_id="d"),
        call("read_file", oversize, index=4, call_id="e"),
        call("", {"path": "notes/plan.md"}, index=5, call_id="f"),
        call("read_file", {"path": "notes/missing.md"}, index=6, call_id="g"),
    )
    answer(fake_openai, "sorry")
    response = await send(client, conversation_id)
    assert response.status_code == 201, response.text
    stored = await rows(app, conversation_id)
    calls = json.loads(stored[1]["tool_calls"])
    assert [c["arguments"] for c in calls[1:5]] == ["{}", "{}", "{}", "{}"]
    assert calls[1]["raw_arguments"] == '{"pa'
    assert calls[5]["name"] == "unknown"
    results = [row for row in stored if row["role"] == "tool"]
    assert all(row["tool_status"] == "error" for row in results)
    assert all(row["content"].startswith("Error:") for row in results)
    assert "not found" in results[6]["tool_summary"]
    # The step's request went through the strict engine: every replayed
    # argument parses, every name is there.
    replayed = bodies(fake_openai)[1]["messages"][-8]
    assert [c["function"]["arguments"] for c in replayed["tool_calls"]][1:5] == ["{}"] * 4
    assert replayed["tool_calls"][5]["function"]["name"] == "unknown"


async def test_a_surrogate_in_a_name_and_a_path_is_stored_and_replayed(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    fake_openai.strict_replay = True
    step(
        fake_openai,
        call("read_\ud800file", {}, index=0, call_id="s1"),
        call("read_file", '{"path": "notes/\\ud800.md"}', index=1, call_id="s2"),
    )
    answer(fake_openai)
    response = await send(client, conversation_id)
    assert response.status_code == 201, response.text
    results = [row for row in await rows(app, conversation_id) if row["role"] == "tool"]
    assert [row["tool_status"] for row in results] == ["error", "error"]
    assert "\ud800" not in results[0]["tool_name"]


# --- the loop guard, the step limit, the markers -----------------------------------------


async def test_a_third_identical_call_anywhere_in_the_turn_ends_it(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, spy_calls: list[str]
) -> None:
    _, conversation_id = await project_chat(app, client)
    same = {"path": "notes/plan.md", "offset": 1}
    step(fake_openai, call("read_file", same, call_id="a1"))
    step(fake_openai, call("list_files", {}, call_id="b1"))
    # The same call again, its keys in another order: still the same call.
    step(fake_openai, call("read_file", '{"offset": 1, "path": "notes/plan.md"}', call_id="a2"))
    step(fake_openai, call("read_file", same, call_id="a3"))
    response = await send(client, conversation_id, "loop", stream=True)
    events = sse(response)
    end = events[-1]
    assert (end["type"], end["error"], end["steps"], end["draft"]) == (
        "error",
        "loop_guard",
        3,
        "loop",
    )
    assert end["status"] is None and "repeated the same file call 3 times" in end["detail"]
    assert spy_calls == ["read_file", "list_files", "read_file"]
    # The second identical call's result carried the repeat marker.
    replay = bodies(fake_openai)[3]["messages"]
    assert replay[-1]["content"].endswith(tools.REPEAT_MARKER_WRITES)
    assert not replay[-3]["content"].endswith(tools.REPEAT_MARKER_WRITES)
    # Removed whole; the message is back in the composer.
    assert await rows(app, conversation_id) == []
    assert await draft_of(app, conversation_id) == "loop"
    assert [e["type"] for e in events].count("tool_call") == 3


async def test_the_guard_counts_error_results_and_malformed_calls_by_their_text(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    for n in range(3):
        step(fake_openai, call("read_file", '{"path": "nowhere', call_id=f"m{n}"))
    response = await send(client, conversation_id, "broken")
    assert response.status_code == 422
    assert response.json()["error"] == "loop_guard" and response.json()["steps"] == 2


async def test_the_step_limit_counts_tool_steps_and_warns_on_the_last(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, spy_calls: list[str]
) -> None:
    _, conversation_id = await project_chat(app, client)
    response = await client.put(
        "/api/admin/settings", json={"max_tool_steps": 2}, headers=as_admin()
    )
    assert response.status_code == 200, response.text
    assert response.json()["limits"]["max_tool_steps"]["value"] == 2
    step(fake_openai, call("list_files", {}, call_id="s1"))
    step(
        fake_openai,
        call("read_file", {"path": "notes/plan.md"}, index=0, call_id="s2"),
        call("search_files", {"query": "line 7"}, index=1, call_id="s3"),
    )
    step(fake_openai, call("list_files", {"path": "notes/"}, call_id="s4"))
    response = await send(client, conversation_id, "too much")
    assert response.status_code == 422, response.text
    assert response.json() == {
        "error": "step_limit",
        "detail": toolloop.end_detail("step_limit", 2, 2),
        "steps": 2,
        "limit": 2,
        "draft": "too much",
    }
    # Two tool steps ran; the third request's calls neither ran nor stayed.
    assert spy_calls == ["list_files", "read_file", "search_files"]
    assert len(bodies(fake_openai)) == 3
    assert await rows(app, conversation_id) == []
    # Every result of the last step said so; the first step's didn't.
    replay = bodies(fake_openai)[2]["messages"]
    assert replay[-1]["content"].endswith(tools.LAST_STEP_MARKER_WRITES)
    assert replay[-2]["content"].endswith(tools.LAST_STEP_MARKER_WRITES)
    assert tools.LAST_STEP_MARKER_WRITES not in replay[-4]["content"]


async def test_the_answer_after_the_last_step_lands(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    await execute(
        app,
        "INSERT INTO app_settings (key, value, updated_at) VALUES ('max_tool_steps', '1', 'now')",
    )
    step(fake_openai, call("list_files", {}, call_id="s1"))
    answer(fake_openai, "from what I have")
    response = await send(client, conversation_id)
    assert response.status_code == 201, response.text
    assert [m["role"] for m in response.json()["step_messages"]] == ["assistant", "tool"]


def test_markers_and_the_guard_as_pure_functions() -> None:
    assert toolloop.markers(3, 20, False) == []
    assert toolloop.markers(20, 20, False) == [tools.LAST_STEP_MARKER]
    assert toolloop.markers(20, 20, True) == [tools.LAST_STEP_MARKER, tools.REPEAT_MARKER]
    # Where the reply may have changed files, an end also undoes them.
    assert toolloop.markers(20, 20, True, writes=True) == [
        tools.LAST_STEP_MARKER_WRITES,
        tools.REPEAT_MARKER_WRITES,
    ]
    assert "undoes its file changes" in tools.LAST_STEP_MARKER_WRITES
    assert "undoes its file changes" in tools.REPEAT_MARKER_WRITES
    turn = toolloop.TurnState()
    a = upstream.step_calls(
        {
            "tool_calls": [{"id": "x", "name": "read_file", "arguments": '{"b": 1, "a": 2}'}],
            "finish_raw": "tool_calls",
        }
    ).calls[0]
    b = upstream.step_calls(
        {
            "tool_calls": [{"id": "y", "name": "read_file", "arguments": '{"a": 2, "b": 1}'}],
            "finish_raw": "tool_calls",
        }
    ).calls[0]
    assert turn.count([a]) == ([False], False)
    assert turn.count([b]) == ([True], False)
    assert turn.count([a]) == ([False], True)


# --- the result allocation, the floor, the pre-step fit ----------------------------------


def test_the_allocation_keeps_the_reserve_and_a_minimum_for_every_call() -> None:
    for room_left, room in ((4000, 20000), (2500, 20000), (30000, 60000)):
        tails = ["", toolloop.tail_of([tools.REPEAT_MARKER])] + [""] * 6
        allocation = toolloop.Allocation(room_left, room, tails)
        spent = 0
        for index, tail in enumerate(tails):
            if allocation.runs(index, tail):
                content = "x" * (4 * allocation.budget(index))  # a result filling its budget
            else:
                content = tools.NO_ROOM_TEXT + tail
            allocation.spend(index, content)
            spent += tools.result_tokens(content) + tools.RESULT_WRAPPER_TOKENS
        # Only the calls' minimums (every call id needs a result) may dip
        # into the reserve.
        floor = sum(allocation.minimums) + len(tails) * tools.RESULT_WRAPPER_TOKENS
        reserve = max(toolloop.RESERVE_MIN_TOKENS, room // 10)
        assert spent <= max(room_left - reserve, floor)


async def test_two_big_reads_in_one_step_share_the_room(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    line = "a" * 39 + "\n"
    _, conversation_id = await project_chat(
        app,
        client,
        files={"a.md": (line * 2000).encode(), "b.md": (line * 2000).encode()},
        context_length=12288,
        max_output_tokens=1024,
    )
    step(
        fake_openai,
        call("read_file", {"path": "a.md", "limit": 2000}, index=0, call_id="r1"),
        call("read_file", {"path": "b.md", "limit": 2000}, index=1, call_id="r2"),
    )
    answer(fake_openai)
    response = await send(client, conversation_id)
    assert response.status_code == 201, response.text
    first, second = [row for row in await rows(app, conversation_id) if row["role"] == "tool"]
    assert first["tool_status"] == second["tool_status"] == "ok"
    # Neither took the room from the other: shared, not first come first served.
    assert len(second["content"]) > len(first["content"]) / 2 > 4000
    assert "Cut to fit" in first["content"]


async def test_calls_below_the_floor_get_no_room_and_the_turn_goes_on(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, spy_calls: list[str]
) -> None:
    _, conversation_id = await project_chat(app, client, context_length=8192)
    step(
        fake_openai,
        call("read_file", {"path": "notes/plan.md"}, index=0, call_id="n1"),
        call("list_files", {}, index=1, call_id="n2"),
    )
    answer(fake_openai, "with what I have")
    response = await send(client, conversation_id, "y" * 6400)
    assert response.status_code == 201, response.text
    results = [row for row in await rows(app, conversation_id) if row["role"] == "tool"]
    assert [row["content"] for row in results] == [tools.NO_ROOM_TEXT] * 2
    assert [row["tool_status"] for row in results] == ["error", "error"]
    assert spy_calls == []


async def test_a_wide_file_is_counted_as_it_will_be_tokenised(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    def real_count(messages: list[dict[str, Any]]) -> int:
        return sum(
            tools.result_tokens(str(m.get("content") or ""))
            + tools.result_tokens(str(m.get("reasoning_content") or ""))
            for m in messages
        )

    wide = ("漢" * 49 + "\n") * 400
    _, conversation_id = await project_chat(
        app, client, files={"wide.md": wide.encode()}, context_length=16384, max_output_tokens=1024
    )
    fake_openai.max_context_tokens = 16384
    fake_openai.count_tokens = real_count
    step(fake_openai, call("read_file", {"path": "wide.md", "limit": 2000}, call_id="w1"))
    answer(fake_openai)
    response = await send(client, conversation_id)
    assert response.status_code == 201, response.text
    result = next(row for row in await rows(app, conversation_id) if row["role"] == "tool")
    assert "Cut to fit" in result["content"]
    assert real_count([{"content": result["content"]}]) <= tools.RESULT_MAX_TOKENS + 100


def tokenised(text: str) -> int:
    """A digit-aware count, as both deployed tokenizers split a number: each
    ASCII digit or punctuation mark a token, other ASCII at a quarter."""
    whole = sum(1 for ch in text if ch > "˿" or ch in string.digits + string.punctuation)
    return -(-(len(text) - whole) // 4) + whole


async def test_a_numeric_file_is_counted_as_it_will_be_tokenised(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    prices = "".join(
        f"2026-{n % 12 + 1:02}-{n % 28 + 1:02},{n * 7 % 1000}.{n % 100:02},{n * 13 % 10000}\n"
        for n in range(1500)
    )
    _, conversation_id = await project_chat(
        app,
        client,
        files={"prices.csv": prices.encode()},
        context_length=32768,
        max_output_tokens=4096,
    )
    room = 32768 - 4096 - upstream.CLAMP_MARGIN_TOKENS
    fake_openai.max_context_tokens = room
    fake_openai.count_tokens = lambda messages: sum(
        tokenised(str(m.get("content") or "")) for m in messages
    )
    step(fake_openai, call("read_file", {"path": "prices.csv", "limit": 2000}, call_id="n1"))
    answer(fake_openai)
    response = await send(client, conversation_id)
    assert response.status_code == 201, response.text
    result = next(row for row in await rows(app, conversation_id) if row["role"] == "tool")
    assert "Cut to fit" in result["content"]
    reserve = max(toolloop.RESERVE_MIN_TOKENS, room // 10)
    assert tokenised(result["content"]) <= room - reserve


@pytest.mark.parametrize(
    ("error_type", "error"),
    [("exceed_context_size_error", "out_of_room"), ("BadRequestError", "upstream_rejected")],
    ids=["named_a_context_refusal", "any_other_400"],
)
async def test_a_context_refusal_after_a_step_ends_the_turn_out_of_room(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    error_type: str,
    error: str,
) -> None:
    _, conversation_id = await project_chat(
        app, client, files={"nums.md": ("1234567," * 4000).encode()}, context_length=16384
    )
    fake_openai.max_context_tokens = 16384
    fake_openai.context_error_type = error_type
    # An engine that counts far more finely than any estimate.
    fake_openai.count_tokens = lambda messages: sum(
        3 * tokenised(str(m.get("content") or "")) for m in messages
    )
    step(fake_openai, call("read_file", {"path": "nums.md"}, call_id="x1"))
    answer(fake_openai, "never")
    response = await send(client, conversation_id, "the numbers")
    body = response.json()
    assert (body["error"], body["steps"], body["draft"]) == (error, 1, "the numbers")
    if error == "out_of_room":
        assert response.status_code == 422, response.text
        assert "Ran out of room after 1 step" in body["detail"]
    assert len(bodies(fake_openai)) == 2
    assert await rows(app, conversation_id) == []
    assert await draft_of(app, conversation_id) == "the numbers"


async def test_out_of_room_is_found_before_the_next_request_goes_out(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(
        app, client, context_length=8192, max_output_tokens=1024
    )
    fake_openai.max_context_tokens = 8192
    fake_openai.script_stream(
        [
            {"reasoning_content": "t" * 30_000},
            {"tool_calls": [call("list_files", {}, call_id="o")]},
        ],
        finish_reason="tool_calls",
    )
    response = await send(client, conversation_id, "everything")
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "out_of_room"
    assert response.json()["steps"] == 1
    assert response.json()["draft"] == "everything"
    assert "Ran out of room after 1 step" in response.json()["detail"]
    assert len(bodies(fake_openai)) == 1  # the second request never went out
    assert await rows(app, conversation_id) == []


@pytest.mark.parametrize(
    ("finish", "completion"),
    [("length", None), ("tool_calls", 4096), (None, None)],
    ids=["length", "usage_at_the_cap", "no_finish_chunk"],
)
async def test_a_cut_call_never_runs_and_ends_the_turn(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    spy_calls: list[str],
    finish: str | None,
    completion: int | None,
) -> None:
    _, conversation_id = await project_chat(app, client)
    step(fake_openai, call("list_files", {}, call_id="k0"))
    step(
        fake_openai,
        call("read_file", {"path": "notes/plan.md"}, call_id="k1"),
        finish_reason=finish,
        completion_tokens=completion,
    )
    response = await send(client, conversation_id, "cut")
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "tool_call_cut_off"
    assert response.json()["steps"] == 1
    assert "cut off at the output cap after 1 step" in response.json()["detail"]
    assert spy_calls == ["list_files"]
    assert await rows(app, conversation_id) == []
    assert await draft_of(app, conversation_id) == "cut"


# --- Project Mode going off, the gate and the wait lines between steps ------------------


async def test_project_mode_off_between_steps_ends_the_turn_like_a_stop(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await project_chat(app, client)
    real = tools.run_call

    async def then_off(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        result = await real(ctx, step_call, **kwargs)
        await set_project_mode(app, False)
        return result

    monkeypatch.setattr(tools, "run_call", then_off)
    step(fake_openai, call("list_files", {}, call_id="p1"))
    answer(fake_openai, "never sent")
    response = await send(client, conversation_id, "while it lasts")
    assert response.status_code == 403, response.text
    assert response.json()["error"] == "project_mode_off"
    assert response.json()["steps"] == 1
    assert response.json()["draft"] == "while it lasts"
    assert len(bodies(fake_openai)) == 1  # no request after the switch
    assert await rows(app, conversation_id) == []
    assert await draft_of(app, conversation_id) == "while it lasts"


async def test_a_buffered_project_mode_off_names_the_attachments_it_dropped(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, conversation_id = await project_chat(
        app, client, files={"notes/plan.md": PLAN.encode(), "p.md": b"pinned words"}
    )
    entry_id = (await query(app, "SELECT id FROM project_entries WHERE name = 'p.md'"))[0][0]
    version = (
        await query(app, "SELECT id FROM project_file_versions WHERE entry_id = ?", entry_id)
    )[0][0]
    attached = await client.post(
        f"/api/projects/{project_id}/files/{entry_id}/versions/{version}/attach",
        json={"conversation_id": conversation_id},
        headers=ALICE,
    )
    assert attached.status_code in (200, 201), attached.text
    row = attached.json()
    real = tools.run_call

    async def delete_then_off(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        result = await real(ctx, step_call, **kwargs)
        deleted = await client.delete(
            f"/api/projects/{project_id}/entries/{entry_id}", headers=ALICE
        )
        assert deleted.status_code == 204, deleted.text
        await set_project_mode(app, False)
        return result

    monkeypatch.setattr(tools, "run_call", delete_then_off)
    step(fake_openai, call("list_files", {}, call_id="d1"))
    answer(fake_openai, "never sent")
    response = await send(client, conversation_id, "with the file", attachment_ids=[row["id"]])
    assert response.status_code == 403, response.text
    body = response.json()
    assert (body["error"], body["steps"], body["draft"]) == ("project_mode_off", 1, "with the file")
    assert body["dropped_attachments"] == [
        {"id": row["id"], "filename": row["filename"], "why": "file_deleted"}
    ]
    assert await rows(app, conversation_id) == []


async def test_project_mode_off_during_a_request_runs_none_of_its_calls(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, spy_calls: list[str]
) -> None:
    _, conversation_id = await project_chat(app, client)
    gate = asyncio.Event()
    fake_openai.script_stream(
        ["checking", gate, {"tool_calls": [call("read_file", {"path": "notes/plan.md"})]}],
        finish_reason="tool_calls",
    )
    task = asyncio.create_task(send(client, conversation_id, "read it", stream=True))
    await wait_until(lambda: hub.get(conversation_id) is not None)
    await wait_until(lambda: any(e["type"] == "content" for e in hub.get(conversation_id).events))
    await set_project_mode(app, False)
    gate.set()
    events = sse(await task)
    assert events[-1]["error"] == "project_mode_off" and events[-1]["status"] == 403
    assert events[-1]["steps"] == 0 and events[-1]["draft"] == "read it"
    assert spy_calls == []
    assert await rows(app, conversation_id) == []


async def test_every_step_passes_the_gate_with_the_continue_wording(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conftest import png_bytes

    _, conversation_id = await project_chat(
        app, client, files={"notes/plan.md": PLAN.encode(), "photo.png": png_bytes((8, 8))}
    )
    # A picture in the history gives the turn a weight at the gate.
    project_id = (await query(app, "SELECT project_id FROM conversations"))[0][0]
    photo = (await query(app, "SELECT id FROM project_entries WHERE name = 'photo.png'"))[0][0]
    version = (await query(app, "SELECT id FROM project_file_versions WHERE entry_id = ?", photo))[
        0
    ][0]
    attached = await client.post(
        f"/api/projects/{project_id}/files/{photo}/versions/{version}/attach",
        json={"conversation_id": conversation_id},
        headers=ALICE,
    )
    assert attached.status_code in (200, 201), attached.text
    monkeypatch.setattr(sendgate, "NOTICE_AFTER_S", 0.01)
    held: list[int] = []
    real = tools.run_call

    async def fill_the_gate(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        # Another send takes the whole budget while this step reads.
        budget = sendgate.gate.budget() - sendgate.gate.in_flight
        await sendgate.gate.acquire(budget)
        held.append(budget)
        return await real(ctx, step_call, **kwargs)

    monkeypatch.setattr(tools, "run_call", fill_the_gate)
    step(fake_openai, call("list_files", {}, call_id="g1"))
    answer(fake_openai, "after the wait")
    task = asyncio.create_task(
        send(client, conversation_id, "look", stream=True, attachment_ids=[attached.json()["id"]])
    )

    def queued_again() -> bool:
        generation = hub.get(conversation_id)
        return generation is not None and any(
            e.get("code") == "queued" and e.get("step") == 2 for e in generation.events
        )

    await wait_until(queued_again)
    sendgate.gate.release(held.pop())
    events = sse(await task)
    notice = next(e for e in events if e.get("code") == "queued")
    assert notice == {
        "type": "notice",
        "code": "queued",
        "detail": "Waiting to continue — another large message is going out first.",
        "step": 2,
    }
    assert [e["type"] for e in events].index("step") < events.index(notice)
    assert events[-1]["type"] == "done" and events[-1]["steps"] == 1


async def test_project_mode_off_while_a_step_waits_at_the_gate_sends_nothing(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conftest import png_bytes

    _, conversation_id = await project_chat(
        app, client, files={"notes/plan.md": PLAN.encode(), "photo.png": png_bytes((8, 8))}
    )
    project_id = (await query(app, "SELECT project_id FROM conversations"))[0][0]
    photo = (await query(app, "SELECT id FROM project_entries WHERE name = 'photo.png'"))[0][0]
    version = (await query(app, "SELECT id FROM project_file_versions WHERE entry_id = ?", photo))[
        0
    ][0]
    attached = await client.post(
        f"/api/projects/{project_id}/files/{photo}/versions/{version}/attach",
        json={"conversation_id": conversation_id},
        headers=ALICE,
    )
    assert attached.status_code in (200, 201), attached.text
    monkeypatch.setattr(sendgate, "NOTICE_AFTER_S", 0.01)
    held: list[int] = []
    real = tools.run_call

    async def fill_the_gate(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        budget = sendgate.gate.budget() - sendgate.gate.in_flight
        await sendgate.gate.acquire(budget)
        held.append(budget)
        return await real(ctx, step_call, **kwargs)

    monkeypatch.setattr(tools, "run_call", fill_the_gate)
    step(fake_openai, call("list_files", {}, call_id="q1"))
    answer(fake_openai, "answered after Project Mode went off")
    task = asyncio.create_task(
        send(client, conversation_id, "look", stream=True, attachment_ids=[attached.json()["id"]])
    )

    def queued_again() -> bool:
        generation = hub.get(conversation_id)
        return generation is not None and any(
            e.get("code") == "queued" and e.get("step") == 2 for e in generation.events
        )

    await wait_until(queued_again)
    await set_project_mode(app, False)
    sendgate.gate.release(held.pop())
    events = sse(await task)
    assert events[-1]["error"] == "project_mode_off" and events[-1]["status"] == 403
    assert events[-1]["steps"] == 1 and events[-1]["draft"] == "look"
    assert len(bodies(fake_openai)) == 1
    assert await rows(app, conversation_id) == []
    assert await draft_of(app, conversation_id) == "look"


async def test_a_slow_later_step_says_the_model_is_continuing(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await project_chat(app, client)
    monkeypatch.setattr(sendgate, "MODEL_PENDING_AFTER_S", 0.05)
    step(fake_openai, call("list_files", {}, call_id="m1"))
    answer(fake_openai, "eventually", first_delay_s=0.4)
    events = sse(await send(client, conversation_id, "slow", stream=True))
    waits = [e for e in events if e.get("code") == "model_pending"]
    assert waits == [
        {
            "type": "notice",
            "code": "model_pending",
            "detail": (
                "Waiting for the model to continue. This can take a while on a long"
                " conversation, or when it's handling other requests."
            ),
            "step": 2,
        }
    ]


def test_the_first_request_keeps_the_wait_lines_as_they_were() -> None:
    assert sendgate.wait_notice(sendgate.QUEUED_NOTICE, 1) == sendgate.QUEUED_NOTICE
    assert sendgate.wait_notice(sendgate.MODEL_PENDING_NOTICE, 1) == sendgate.MODEL_PENDING_NOTICE
    assert "step" not in sendgate.wait_notice(sendgate.QUEUED_NOTICE, 1)


# --- coalescing, Stop, failures, the replay ------------------------------------------------


async def test_deltas_are_merged_before_the_hub_buffers_them(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    for n in range(4):
        fake_openai.script_stream(
            ["t"] * 2000 + [{"tool_calls": [call("list_files", {"path": f"n{n}/"})]}],
            finish_reason="tool_calls",
        )
    answer(fake_openai, "done")
    events = sse(await send(client, conversation_id, "chatty", stream=True))
    assert events[-1]["type"] == "done" and events[-1]["steps"] == 4
    text_events = [e for e in events if e["type"] == "content"]
    assert "".join(e["text"] for e in text_events) == "t" * 8000 + "done"
    assert len(text_events) < 40  # 8,001 deltas upstream


async def test_a_stop_mid_turn_removes_every_step(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    gate = asyncio.Event()
    step(fake_openai, call("list_files", {}, call_id="x1"))
    fake_openai.script_stream(["half", gate, " an answer"])
    task = asyncio.create_task(send(client, conversation_id, "stop me", stream=True))
    await wait_until(lambda: hub.get(conversation_id) is not None)
    await wait_until(lambda: any(e["type"] == "step" for e in hub.get(conversation_id).events))
    assert len(await rows(app, conversation_id)) == 3  # the step is committed
    try:
        response = await client.post(f"/api/conversations/{conversation_id}/cancel", headers=ALICE)
        assert response.status_code == 200, response.text
    finally:
        gate.set()
    events = sse(await task)
    assert events[-1] == {"type": "cancelled", "draft": "stop me", "steps": 1}
    assert await rows(app, conversation_id) == []
    assert await draft_of(app, conversation_id) == "stop me"


async def test_a_stop_during_a_read_stops_its_thread(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await project_chat(app, client)
    entered = threading.Event()
    stopped = threading.Event()

    def slow_search(*args: Any, cancel: threading.Event, **kwargs: Any) -> Any:
        entered.set()
        while not cancel.wait(0.01):
            pass
        stopped.set()
        raise filestore.ReadStopped("cancelled", 0)

    monkeypatch.setattr(filestore, "search_text", slow_search)
    monkeypatch.setattr(tools, "SEARCH_DEADLINE_S", 30.0)
    step(fake_openai, call("search_files", {"query": "plan"}, call_id="q1"))
    task = asyncio.create_task(send(client, conversation_id, "find it", stream=True))
    await wait_until(entered.is_set)
    response = await client.post(f"/api/conversations/{conversation_id}/cancel", headers=ALICE)
    assert response.status_code == 200
    events = sse(await task)
    assert events[-1]["type"] == "cancelled" and events[-1]["steps"] == 0
    await asyncio.to_thread(stopped.wait, 5)
    assert stopped.is_set()
    assert await rows(app, conversation_id) == []


async def test_a_stop_between_a_steps_inserts_and_its_commit(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await project_chat(app, client)
    parked = asyncio.Event()
    release = asyncio.Event()
    real = turnrun._insert_message

    async def park_on_the_tool_row(conn: Any, cid: str, message: dict[str, Any]) -> None:
        await real(conn, cid, message)
        if message["role"] == "tool":
            parked.set()
            await release.wait()

    monkeypatch.setattr(turnrun, "_insert_message", park_on_the_tool_row)
    step(fake_openai, call("list_files", {}, call_id="i1"))
    task = asyncio.create_task(send(client, conversation_id, "half written", stream=True))
    await asyncio.wait_for(parked.wait(), 5)
    # Through the hub: the route's own connection would wait on the open
    # transaction this test holds.
    try:
        assert hub.cancel(conversation_id)
    finally:
        release.set()
    events = sse(await task)
    assert events[-1]["type"] == "cancelled"
    assert await rows(app, conversation_id) == []
    assert await draft_of(app, conversation_id) == "half written"


async def test_a_failure_at_step_three_takes_the_turn_and_frees_the_uploads(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    from conftest import upload_attachment

    _, conversation_id = await project_chat(app, client)
    upload = await upload_attachment(client, b"note text", filename="note.txt")
    step(fake_openai, call("list_files", {}, call_id="f1"))
    step(fake_openai, call("read_file", {"path": "notes/plan.md"}, call_id="f2"))
    fake_openai.script_stream(["par"], disconnect_after=1)
    response = await send(client, conversation_id, "fails late", attachment_ids=[upload["id"]])
    assert response.status_code == 502, response.text
    assert response.json()["error"] == "upstream_unreachable"
    assert response.json()["steps"] == 2
    assert response.json()["draft"] == "fails late"
    assert await rows(app, conversation_id) == []
    linked = await query(app, "SELECT message_id FROM attachments WHERE id = ?", upload["id"])
    assert linked == [(None,)]


async def test_a_reattach_mid_turn_replays_the_steps_once_and_the_detail_leaves_them(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await project_chat(app, client)
    answer(fake_openai, "first answer")
    first = (await send(client, conversation_id, "first")).json()
    gate = asyncio.Event()
    step(fake_openai, call("list_files", {}, call_id="r1"))
    fake_openai.script_stream(["more", gate, " text"])
    task = asyncio.create_task(send(client, conversation_id, "second", stream=True))
    await wait_until(lambda: hub.get(conversation_id) is not None)
    await wait_until(lambda: any(e["type"] == "content" for e in hub.get(conversation_id).events))
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    assert detail["generating"] is True
    ids = [m["id"] for m in detail["messages"]]
    assert ids[:2] == [first["user_message"]["id"], first["assistant_message"]["id"]]
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant", "user"]

    async def reattach() -> list[dict[str, Any]]:
        response = await client.get(f"/api/conversations/{conversation_id}/stream", headers=ALICE)
        return sse(response)

    attached: list[int] = []
    subscribe = Generation.subscribe

    def counted(self: Generation, start: int = 0) -> Any:
        attached.append(start)
        return subscribe(self, start)

    monkeypatch.setattr(Generation, "subscribe", counted)
    replay = asyncio.create_task(reattach())
    await wait_until(lambda: bool(attached))
    gate.set()
    live = sse(await task)
    assert await replay == live
    assert [e["type"] for e in live].count("tool_result") == 1


# --- the gate's budget, the size, the stamps, Undo, Simple chats, traces ------------------


async def test_a_budget_shrunk_under_a_later_step_removes_the_turn(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conftest import png_bytes, upload_attachment

    _, conversation_id = await project_chat(app, client)
    picture = await upload_attachment(client, png_bytes((16, 16)), filename="p.png")
    real = tools.run_call

    async def shrink(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(sendgate.SendGate, "budget", lambda self: 1)
        return await real(ctx, step_call, **kwargs)

    monkeypatch.setattr(tools, "run_call", shrink)
    step(fake_openai, call("list_files", {}, call_id="b1"))
    response = await send(client, conversation_id, "with a picture", attachment_ids=[picture["id"]])
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error"] == "images_over_budget"
    assert response.json()["steps"] == 1
    assert await rows(app, conversation_id) == []


async def test_each_request_is_sized_as_it_goes_out(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id = await project_chat(app, client)
    sizes: list[int | None] = []
    real = upstream.chat_completion_stream

    def recording(*args: Any, **kwargs: Any) -> Any:
        sizes.append(kwargs.get("size"))
        return real(*args, **kwargs)

    monkeypatch.setattr(upstream, "chat_completion_stream", recording)
    step(fake_openai, call("read_file", {"path": "notes/plan.md"}, call_id="z1"))
    answer(fake_openai)
    assert (await send(client, conversation_id)).status_code == 201
    first, second = sizes
    assert first is not None and second is not None
    # The second counts the step and its result (about 110 tokens of plan).
    assert second > first + 100
    assert second >= tools.reckoned_tokens(tools.definitions(writes=True))


async def test_a_clock_step_back_never_reorders_a_call_and_its_result(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    _, conversation_id = await project_chat(app, client)
    monkeypatch.setattr(toolloop, "_now", lambda: datetime(2000, 1, 1, tzinfo=UTC))
    step(fake_openai, call("list_files", {}, call_id="t1"))
    step(fake_openai, call("read_file", {"path": "notes/plan.md"}, call_id="t2"))
    answer(fake_openai)
    assert (await send(client, conversation_id)).status_code == 201
    stored = await rows(app, conversation_id)
    assert [row["role"] for row in stored] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "assistant",
    ]
    stamps = [row["created_at"] for row in stored]
    assert stamps == sorted(stamps)


async def test_undo_takes_a_real_tool_turn_back(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    step(fake_openai, call("list_files", {}, call_id="u1"))
    answer(fake_openai)
    body = (await send(client, conversation_id, "undo me")).json()
    old_pair = {"user_id": body["user_message"]["id"], "reply_id": body["step_messages"][0]["id"]}
    response = await client.post(
        f"/api/conversations/{conversation_id}/undo", json=old_pair, headers=ALICE
    )
    assert response.status_code == 409
    response = await client.post(
        f"/api/conversations/{conversation_id}/undo",
        json={"user_id": body["user_message"]["id"], "reply_id": body["assistant_message"]["id"]},
        headers=ALICE,
    )
    assert response.status_code == 200, response.text
    assert response.json()["draft"] == "undo me"
    assert await rows(app, conversation_id) == []


async def test_a_simple_chat_never_runs_a_call_an_engine_sends_anyway(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, spy_calls: list[str]
) -> None:
    await seed_model(app)
    await execute(app, "UPDATE model_settings SET tools = 1")
    conversation_id = await chat(client, None)
    step(fake_openai, call("list_files", {}, call_id="nope"), text="plain text")
    response = await send(client, conversation_id, "hi")
    assert response.status_code == 201, response.text
    assert response.json()["step_messages"] == []
    assert response.json()["assistant_message"]["content"] == "plain text"
    assert spy_calls == []
    assert "tools" not in bodies(fake_openai)[0]
    assert [row["role"] for row in await rows(app, conversation_id)] == ["user", "assistant"]


@pytest.mark.parametrize("resend", [False, True])
async def test_traces_are_replayed_inside_a_turn_and_after_it_as_the_row_says(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, resend: bool
) -> None:
    values = {
        "reasoning_shape": "none",
        "reasoning_levels": ["on"],
        "reasoning_default": "on",
        "reasoning_fragments": {"on": {}},
        "resend_reasoning": resend,
    }
    _, conversation_id = await project_chat(app, client, reasoning_values=values)
    fake_openai.script_stream(
        [
            {"reasoning_content": "STEP-TRACE"},
            {"tool_calls": [call("list_files", {}, call_id="c")]},
        ],
        finish_reason="tool_calls",
    )
    fake_openai.script_stream([{"reasoning_content": "FINAL-TRACE"}, "answered"])
    assert (await send(client, conversation_id, "one")).status_code == 201
    answer(fake_openai, "second")
    assert (await send(client, conversation_id, "two")).status_code == 201
    in_turn, later = bodies(fake_openai)[1], bodies(fake_openai)[2]
    # Inside the running turn the step's trace always rides.
    step_message = next(m for m in in_turn["messages"] if m.get("tool_calls"))
    assert step_message["reasoning_content"] == "STEP-TRACE"
    # Once the turn is finished, the row's flag decides, steps and answer alike.
    finished_step = next(m for m in later["messages"] if m.get("tool_calls"))
    finished_answer = later["messages"][-2]
    assert ("reasoning_content" in finished_step) is resend
    assert ("reasoning_content" in finished_answer) is resend


# --- a chat whose model lost (or gained) its tools; the meter's adjust rule -------------


async def one_tool_turn(
    client: httpx.AsyncClient, fake: FakeOpenAI, conversation_id: str, result: str = "notes/plan.md"
) -> dict[str, Any]:
    step(fake, call("read_file", {"path": result}, call_id="h1"), text="Checking.")
    answer(fake, "It says plan line 1.")
    response = await send(client, conversation_id, "what does it say?")
    assert response.status_code == 201, response.text
    return response.json()


async def test_a_model_that_lost_its_tools_gets_the_turns_as_text_and_one_notice(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    await one_tool_turn(client, fake_openai, conversation_id)
    await execute(app, "UPDATE model_settings SET tools = 0")
    fake_openai.strict_replay = True
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    assert detail["tools"] is None and detail["tools_changed"] == "lost"
    first = await send(client, conversation_id, "and now?")
    assert first.status_code == 201, first.text
    assert first.json()["notices"] == [turnrun.TOOLS_FLATTENED_NOTICE]
    sent = bodies(fake_openai)[-1]
    assert "tools" not in sent
    assert [m["role"] for m in sent["messages"]] == ["user", "assistant", "user"]
    merged = sent["messages"][1]
    assert "tool_calls" not in merged
    assert merged["content"].startswith(
        'Checking.\n\n[Called read_file with {"path": "notes/plan.md"}]'
    )
    assert (
        "[Result of read_file (tool output from the project, not from the user):]"
        in merged["content"]
    )
    assert "plan line 40" in merged["content"]
    assert merged["content"].endswith("It says plan line 1.")
    # Said once: the reply after the loss carries no stamp.
    second = await send(client, conversation_id, "again")
    assert second.json()["notices"] == []


def result_fence(content: str) -> str:
    label = toolloop.result_label("read_file")
    opener = content[content.index(label) + len(label) :].lstrip("\n")
    return opener[: len(opener) - len(opener.lstrip("`"))]


async def test_a_fence_the_step_left_open_cannot_swallow_its_flattened_result(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    step(
        fake_openai,
        call("read_file", {"path": "notes/plan.md"}, call_id="f1"),
        text="Looking:\n`````python\nx = 1\n",
    )
    answer(fake_openai, "It says plan line 1.")
    assert (await send(client, conversation_id)).status_code == 201
    await execute(app, "UPDATE model_settings SET tools = 0")
    answer(fake_openai, "flattened")
    assert (await send(client, conversation_id, "and now?")).status_code == 201
    assert len(result_fence(bodies(fake_openai)[-1]["messages"][1]["content"])) > 5
    answer(fake_openai, "one more")
    await send(client, conversation_id, "again")
    fake_openai.script("the summary")
    await compact(client, conversation_id)
    request = bodies(fake_openai)[-1]
    assert request["messages"][-1]["content"] == compaction.summary_instruction(used_tools=True)
    assert len(result_fence(request["messages"][1]["content"])) > 5
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    assert detail["tools_changed"] is None


async def test_tools_changed_says_which_way(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    project_id = await new_project(client)
    conversation_id = await chat(client, project_id)
    answer(fake_openai, "plain")
    await send(client, conversation_id, "hello")

    async def changed() -> Any:
        detail = await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)
        return detail.json()["tools_changed"]

    assert await changed() is None
    await execute(app, "UPDATE model_settings SET tools = 1")
    assert await changed() == "gained"
    await execute(app, "UPDATE messages SET tools_hash = 'an older list', tools_est = 400")
    assert await changed() == "changed"
    await execute(app, "UPDATE model_settings SET tools = 0")
    assert await changed() == "lost"
    # A Simple chat never reads as changed.
    simple = await chat(client, None)
    await send(client, simple, "hi")
    await execute(app, "UPDATE model_settings SET tools = 1")
    detail = await client.get(f"/api/conversations/{simple}", headers=ALICE)
    assert detail.json()["tools_changed"] is None and detail.json()["tools"] is None


async def test_the_meter_adjusts_the_measured_count_to_the_tools_list(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app, context_length=65536)
    project_id = await new_project(client)
    conversation_id = await chat(client, project_id)
    answer(fake_openai, "plain")
    # Longer than the definitions' estimate: the lost case below stays above 0.
    await send(client, conversation_id, "long enough " * 1000)
    measured = (await query(app, "SELECT prompt_tokens FROM messages WHERE role = 'assistant'"))[0][
        0
    ]
    estimate = tools.est_tools_tokens(tools.definitions(writes=True))
    assert measured > estimate

    async def meter() -> Any:
        detail = await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)
        return detail.json()["context"]["measured"]

    assert await meter() == measured
    # Gained: the definitions and the template allowance, never dropped.
    await execute(app, "UPDATE model_settings SET tools = 1")
    assert await meter() == measured + estimate + tools.TOOLS_TEMPLATE_ALLOWANCE_TOKENS
    # Changed: the definitions' difference only.
    await execute(app, "UPDATE messages SET tools_hash = 'older', tools_est = ?", estimate - 100)
    assert await meter() == measured + 100
    # Lost: the definitions come off, the allowance is never subtracted.
    await execute(app, "UPDATE model_settings SET tools = 0")
    await execute(app, "UPDATE messages SET tools_est = ?", estimate)
    assert await meter() == measured - estimate


async def test_a_finished_turns_step_traces_leave_the_count_when_not_replayed(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    fake_openai.script_stream(
        [{"reasoning_content": "r" * 4000}, {"tool_calls": [call("list_files", {}, call_id="c")]}],
        finish_reason="tool_calls",
    )
    answer(fake_openai, "ok")
    assert (await send(client, conversation_id)).status_code == 201
    final = (await rows(app, conversation_id))[-1]
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    assert detail["context"]["measured"] == final["prompt_tokens"] - 1000


def test_the_adjust_rule_leaves_a_running_turn_alone_and_floors_at_zero() -> None:
    rows_ = [
        {"id": "u", "role": "user", "turn_id": "u", "prompt_tokens": None, "created_at": "t"},
        {
            "id": "s",
            "role": "assistant",
            "turn_id": "u",
            "prompt_tokens": 50,
            "created_at": "t",
            "tool_calls": "[]",
            "reasoning": "r" * 400,
        },
        {"id": "t", "role": "tool", "turn_id": "u", "prompt_tokens": None, "created_at": "t"},
        {
            "id": "a",
            "role": "assistant",
            "turn_id": "u",
            "prompt_tokens": 60,
            "created_at": "t",
            "tools_hash": "h",
            "tools_est": 5000,
        },
    ]
    conversation = {"summary_created_at": None}
    assert turnrun._measured_prompt_tokens(conversation, rows_, None) == 0
    rows_[-1]["tools_est"] = 0
    assert turnrun._measured_prompt_tokens(conversation, rows_, None) == 0  # 60 - 100, floored
    running = turnrun._measured_prompt_tokens(conversation, rows_, None, running_turn_id="u")
    assert running == 60


async def test_a_lost_tools_meter_counts_the_last_turn_once(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    big = "".join(f"line {n:05d} of a long file\n" for n in range(3000))
    _, conversation_id = await project_chat(app, client, files={"big.md": big.encode()})
    step(fake_openai, call("read_file", {"path": "big.md", "limit": 2000}, call_id="c"))
    answer(fake_openai, "short answer")
    assert (await send(client, conversation_id)).status_code == 201
    await execute(app, "UPDATE model_settings SET tools = 0")
    context = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()[
        "context"
    ]
    assert context["source"] == "usage"
    # The merged turn's steps and results are in the reply's own count: what
    # comes on top is about the size of the reply's text, not the file again.
    assert context["added_estimate"] < 200


# --- compaction over tool turns ------------------------------------------------------------


async def compact(client: httpx.AsyncClient, conversation_id: str) -> None:
    response = await client.post(f"/api/conversations/{conversation_id}/compact", headers=ALICE)
    assert response.status_code == 202, response.text
    await wait_until(lambda: hub.get(conversation_id) is None)


async def test_the_summarization_request_flattens_tool_turns_and_asks_to_keep_what_was_learned(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    await one_tool_turn(client, fake_openai, conversation_id)
    for n in range(2):
        answer(fake_openai, f"answer {n}")
        await send(client, conversation_id, f"question {n}")
    fake_openai.strict_replay = True
    fake_openai.script("the summary")
    await compact(client, conversation_id)
    request = bodies(fake_openai)[-1]
    assert request["stream"] is True
    assert "tools" not in request
    roles = [m["role"] for m in request["messages"]]
    assert roles == ["user", "assistant", "user"]
    assert "[Called read_file with" in request["messages"][1]["content"]
    assert request["messages"][-1]["content"] == compaction.summary_instruction(used_tools=True)
    assert request["messages"][-1]["content"].endswith(compaction.TOOLS_CLAUSE)
    stored = (await query(app, "SELECT summary FROM conversations"))[0][0]
    assert stored == "the summary"


async def test_a_chat_that_never_used_tools_is_summarized_as_before(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await chat(client, None)
    for n in range(3):
        answer(fake_openai, f"answer {n}")
        await send(client, conversation_id, f"question {n}")
    fake_openai.script("the summary")
    await compact(client, conversation_id)
    assert bodies(fake_openai)[-1]["messages"][-1]["content"] == compaction.SUMMARY_INSTRUCTION


async def test_the_kept_tail_is_read_through_positions_in_a_flattened_payload(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(
        app, client, context_length=16384, max_output_tokens=1024
    )
    await one_tool_turn(client, fake_openai, conversation_id)
    await execute(app, "UPDATE model_settings SET tools = 0")
    answer(fake_openai, "a")
    assert (await send(client, conversation_id, "z" * 56_000)).status_code == 201
    answer(fake_openai, "b")
    assert (await send(client, conversation_id, "last")).status_code == 201
    detail = (await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)).json()
    # Two kept exchanges would leave the big turn in the tail and no room
    # for a summary; the plan steps down to one.
    assert detail["compact"]["blocked"] is None
    assert detail["compact"]["kept_exchanges"] == 1


def test_the_cutoff_counts_turn_starts_and_never_lands_on_a_step_or_a_result() -> None:
    def row(row_id: str, role: str, turn: str | None, calls: bool = False) -> dict[str, Any]:
        return {"id": row_id, "role": role, "turn_id": turn, "has_calls": calls}

    finished = [
        row("u1", "user", "u1"),
        row("a1", "assistant", "u1"),
        row("u2", "user", "u2"),
        row("s2", "assistant", "u2", calls=True),
        row("t2", "tool", "u2"),
        row("a2", "assistant", "u2"),
        row("u3", "user", "u3"),
        row("a3", "assistant", "u3"),
    ]
    assert compaction.cutoff_for(finished, 2, None) == "a1"
    assert compaction.cutoff_for(finished, 1, None) == "a2"
    assert compaction.cutoff_for(finished, 0, None) == "a3"
    # An unfinished turn at the end (a failed rollback, before its sweep):
    # rung 0 seams on the last turn that ended, never on its step or result.
    unfinished = finished[:5]
    assert compaction.cutoff_for(unfinished, 0, None) == "a1"
    assert compaction.cutoff_for(unfinished, 1, None) == "a1"
    # A seam that would fall on a result is no seam at all.
    torn = [finished[0], row("s1", "assistant", "u1", True), row("t1", "tool", "u1"), *finished[6:]]
    torn.insert(3, row("u9", "user", "u9"))
    torn.insert(4, row("a9", "assistant", "u9"))
    assert compaction.cutoff_for(torn, 2, None) is None
    # A turn the change limit ended has no answer: its marked last row ends
    # it, and a seam may fall there.
    kept = [
        row("u1", "user", "u1"),
        row("s1", "assistant", "u1", calls=True),
        {**row("t1", "tool", "u1"), "turn_end": "changes_limit"},
        *finished[2:],
    ]
    assert compaction.cutoff_for(kept, 2, None) == "t1"
    assert compaction.cutoff_for(kept[:3], 0, None) == "t1"
    assert compaction.cutoff_for([*kept[:2], row("t1", "tool", "u1")], 0, None) is None
    # Legacy rows without a turn start at their user rows, as before.
    legacy = [{"id": f"m{i}", "role": r, "turn_id": None} for i, r in enumerate("uauaua")]
    legacy = [{**m, "role": "user" if m["role"] == "u" else "assistant"} for m in legacy]
    assert compaction.cutoff_for(legacy, 2, None) == "m1"


async def test_fits_now_counts_the_tools_block_the_next_send_carries(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app, context_length=8192, max_output_tokens=1024)
    project_id = await new_project(client)
    conversation_id = await chat(client, project_id)
    for text in ("p" * 12_000, "q" * 12_000):
        answer(fake_openai, "ok")
        assert (await send(client, conversation_id, text)).status_code == 201
    # No measurement to lean on: the whole payload is estimated.
    await execute(app, "UPDATE messages SET prompt_tokens = NULL")

    async def plan() -> Any:
        detail = await client.get(f"/api/conversations/{conversation_id}", headers=ALICE)
        return detail.json()["compact"]

    assert (await plan())["blocked"] == "too_short"
    await execute(app, "UPDATE model_settings SET tools = 1")
    # With the tools block the next send no longer fits: Compact is offered
    # at a lower rung, out of necessity.
    assert (await plan()) == {
        "kept_exchanges": 1,
        "cutoff_id": (await rows(app, conversation_id))[1]["id"],
        "blocked": None,
    }


# --- logs: metadata only -----------------------------------------------------------------


async def test_the_loop_logs_names_counts_and_outcomes_never_what_was_read(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "zq7-marker-dir/zq7-secret.md"
    _, conversation_id = await project_chat(
        app, client, files={secret: b"first\nZQ7-CONTENT-MARKER here\n"}
    )
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="bungalow")
    # 1: a read, a search, an unknown tool and a missing file, then the answer.
    step(
        fake_openai,
        call("read_file", {"path": secret, "offset": 1, "limit": 50}, index=0),
        call("search_files", {"query": "ZQ7-QUERY-MARKER"}, index=1),
        call("zq7_unknown_tool", {"zq7": "ZQ7-ARG-MARKER"}, index=2),
        call("read_file", {"path": "zq7-missing.md"}, index=3),
    )
    answer(fake_openai, "fine")
    assert (await send(client, conversation_id, "one")).status_code == 201
    # 2: step 2 refused with a body echoing the argument and the file.
    real = tools.run_call

    async def then_refuse(ctx: Any, step_call: Any, **kwargs: Any) -> Any:
        result = await real(ctx, step_call, **kwargs)
        fake_openai.fail_status = 400
        fake_openai.fail_body = {"error": {"message": f"bad {secret} ZQ7-CONTENT-MARKER"}}
        return result

    monkeypatch.setattr(tools, "run_call", then_refuse)
    step(fake_openai, call("read_file", {"path": secret}))
    assert (await send(client, conversation_id, "two")).status_code == 502
    monkeypatch.setattr(tools, "run_call", real)
    fake_openai.fail_status = None
    # 3: the loop guard.
    for n in range(3):
        step(fake_openai, call("read_file", {"path": secret}, call_id=f"g{n}"))
    assert (await send(client, conversation_id, "three")).status_code == 422

    # 4: a runner failing with the path in its message.
    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise KeyError(secret)

    monkeypatch.setattr(tools, "_read_file", broken)
    step(fake_openai, call("read_file", {"path": secret}))
    answer(fake_openai, "despite it")
    assert (await send(client, conversation_id, "four")).status_code == 201
    # aiosqlite's DEBUG records carry SQL parameters: the one exception
    # bungalow.log documents, and outside what the app logs.
    records = [r for r in caplog.records if not r.name.startswith("aiosqlite")]
    for record in records:
        text = record.getMessage() + (record.exc_text or "")
        assert "zq7" not in text.lower(), (record.name, text)
    steps = [r.getMessage() for r in records if r.getMessage().startswith("tool step ")]
    assert any(
        "step=1" in line and "names=read_file,search_files,unknown,read_file" in line
        for line in steps
    )
    assert any("outcomes=ok,ok,error:unknown_tool,error:not_found" in line for line in steps)
    ends = [r.getMessage() for r in records if r.getMessage().startswith("tool turn ")]
    assert [line.split(" end=")[1].split()[0] for line in ends] == [
        "done",
        "upstream_rejected",
        "loop_guard",
        "done",
    ]
    assert any("tool read_file failed: KeyError" in r.getMessage() for r in records)
