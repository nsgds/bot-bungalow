"""A reply that fails or is cut off is not stored as a normal one: an error
frame inside an opened stream raises ``UpstreamStreamFailed`` (no body text
carried) and the send fails as ``upstream_failed`` — no answer row, the
message back in the draft; a reply cut off at the output cap stores
``finish_reason = 'length'`` and the detail serves it; a kept end's last row
serves its ``turn_end``."""

import json
from typing import Any

import httpx
import pytest
from conftest import as_admin
from fake_openai import RAW_FRAME, FakeOpenAI
from fastapi import FastAPI
from test_messaging import detail, garden
from test_tool_loop import call, send, sse, step

from bungalow import upstream
from bungalow.upstream import UpstreamRejected, UpstreamStreamFailed, chat_completion_stream

ERROR_FRAME = {
    RAW_FRAME: {
        "error": {
            "message": "CUDA error: the secret prompt text",
            "code": "upstream_error",
            "type": "server_error",
        }
    }
}


def endpoint_row() -> dict[str, Any]:
    return {"id": "ep-1", "base_url": "http://fake", "api_key": None, "send_include_usage": 0}


def model_row() -> dict[str, Any]:
    return {
        "endpoint_id": "ep-1",
        "model": "test-model",
        "context_length": 8192,
        "max_output_tokens": 512,
        "reasoning_kind": "none",
        "output_cap_param": None,
    }


def frames(*payloads: Any) -> bytes:
    out = b""
    for payload in payloads:
        data = payload if isinstance(payload, str) else json.dumps(payload)
        out += b"data: " + data.encode() + b"\n\n"
    return out


def delta(text: str) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}


async def collect(body: bytes) -> tuple[list[dict[str, Any]], BaseException | None]:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, content=body
        )
    )
    events: list[dict[str, Any]] = []
    async with httpx.AsyncClient(transport=transport, base_url="http://fake") as client:
        try:
            async for event in chat_completion_stream(
                endpoint_row(), model_row(), [{"role": "user", "content": "hi"}], client=client
            ):
                events.append(event)
        except UpstreamRejected as err:
            return events, err
    return events, None


async def test_an_error_frame_mid_stream_raises_and_yields_no_done() -> None:
    error = {"error": {"message": "the secret prompt text", "code": "upstream_error"}}
    body = frames(delta("one"), delta("two"), delta("three"), error, "[DONE]")
    events, err = await collect(body)
    assert isinstance(err, UpstreamStreamFailed)
    assert (err.status, err.code, err.error_type) == (200, "upstream_error", None)
    assert "secret" not in str(err) and "secret" not in err.detail
    assert [e["text"] for e in events if e["type"] == "content"] == ["one", "two", "three"]
    assert not any(e["type"] == "done" for e in events)


async def test_an_error_key_beside_usable_choices_or_null_is_not_a_failure() -> None:
    body = frames(
        {**delta("one"), "error": None},
        {**delta("two"), "error": {"code": "warning"}},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        "[DONE]",
    )
    events, err = await collect(body)
    assert err is None
    assert events[-1]["type"] == "done" and events[-1]["content"] == "onetwo"


async def test_a_finish_reason_of_error_is_a_failure_and_stop_is_not() -> None:
    failing = {
        "error": {"message": "the secret prompt text", "code": "upstream_error"},
        "choices": [{"index": 0, "delta": {}, "finish_reason": "error"}],
    }
    events, err = await collect(frames(delta("one"), failing, "[DONE]"))
    assert isinstance(err, UpstreamStreamFailed)
    assert (err.code, err.error_type) == ("upstream_error", None)
    assert "secret" not in err.detail
    assert not any(e["type"] == "done" for e in events)
    # Without the error key, the finish reason alone is enough.
    bare = {"choices": [{"index": 0, "delta": {}, "finish_reason": "error"}]}
    _, err = await collect(frames(delta("one"), bare, "[DONE]"))
    assert isinstance(err, UpstreamStreamFailed)
    # Control: the same chunk finishing "stop" is a whole reply.
    stop = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    events, err = await collect(frames(delta("one"), stop, "[DONE]"))
    assert err is None and events[-1]["type"] == "done"


async def test_a_vllm_error_object_is_a_failure() -> None:
    vllm = {
        "object": "error",
        "message": "the secret prompt text",
        "type": "BadRequestError",
        "param": None,
        "code": 400,
    }
    events, err = await collect(frames(delta("one"), vllm, "[DONE]"))
    assert isinstance(err, UpstreamStreamFailed)
    assert (err.code, err.error_type) == (None, "BadRequestError")
    assert "secret" not in str(err) and "secret" not in err.detail
    assert not any(e["type"] == "done" for e in events)
    # Control: an ordinary chunk's object never fails it.
    chunk = {"object": "chat.completion.chunk", **delta("two")}
    stop = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    events, err = await collect(frames(delta("one"), chunk, stop, "[DONE]"))
    assert err is None and events[-1]["content"] == "onetwo"


def test_the_failure_maps_to_upstream_failed() -> None:
    from bungalow import turnrun

    failure = turnrun._upstream_failure(
        UpstreamStreamFailed(200, "endpoint reported an error mid-stream", "upstream_error")
    )
    assert failure == {
        "error": "upstream_failed",
        "status": 200,
        "code": "upstream_error",
        "detail": "the model stopped with an error partway through its reply",
    }
    assert not upstream.context_refusal(UpstreamStreamFailed(200, "x"))


async def test_a_send_whose_stream_errors_fails_and_its_text_goes_back(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    (planner,) = await garden(app, client, "Planner")
    fake_openai.script_stream(["Hel", "lo ", "wor", ERROR_FRAME, "ld"])
    response = await send(client, planner, "say hello", stream=True)
    assert response.status_code == 200
    events = sse(response)
    shown = "".join(e["text"] for e in events if e["type"] == "content")
    assert shown and "Hello wor".startswith(shown)
    terminal = events[-1]
    assert {key: terminal[key] for key in ("type", "error", "status", "code", "draft")} == {
        "type": "error",
        "error": "upstream_failed",
        "status": 200,
        "code": "upstream_error",
        "draft": "say hello",
    }
    assert "secret" not in response.text
    chat = await detail(client, planner)
    assert chat["messages"] == [] and chat["draft"] == "say hello"


async def test_the_buffered_twin_answers_502_with_the_draft(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    (planner,) = await garden(app, client, "Planner")
    fake_openai.script_stream(["Hel", "lo ", "wor", ERROR_FRAME, "ld"])
    response = await send(client, planner, "say hello", stream=False)
    assert response.status_code == 502, response.text
    body = response.json()
    assert {key: body[key] for key in ("error", "status", "code", "draft", "steps")} == {
        "error": "upstream_failed",
        "status": 200,
        "code": "upstream_error",
        "draft": "say hello",
        "steps": 0,
    }
    assert body["detail"] == "the model stopped with an error partway through its reply"
    assert "secret" not in response.text
    chat = await detail(client, planner)
    assert chat["messages"] == [] and chat["draft"] == "say hello"


async def test_a_cut_off_reply_stores_and_serves_its_finish_reason(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    (planner,) = await garden(app, client, "Planner")
    fake_openai.script_stream(["cut sh"], finish_reason="length")
    assert (await send(client, planner, "write a lot")).status_code == 201
    fake_openai.script_stream(["fine"], finish_reason="stop")
    assert (await send(client, planner, "and again")).status_code == 201
    messages = (await detail(client, planner))["messages"]
    assert [(m["role"], m.get("finish_reason"), m["turn_end"]) for m in messages] == [
        ("user", None, None),
        ("assistant", "length", None),
        ("user", None, None),
        ("assistant", None, None),
    ]
    assert "finish_reason" not in messages[0]


@pytest.mark.parametrize("finish", ["content_filter"])
async def test_a_filtered_reply_stores_its_finish_reason(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, finish: str
) -> None:
    (planner,) = await garden(app, client, "Planner")
    fake_openai.script_stream(["par"], finish_reason=finish)
    assert (await send(client, planner, "go")).status_code == 201
    (_, answer) = (await detail(client, planner))["messages"]
    assert answer["finish_reason"] == finish


async def test_a_kept_end_serves_its_turn_end_after_a_reload(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    (planner,) = await garden(app, client, "Planner")
    await client.put("/api/admin/settings", json={"max_file_changes": 1}, headers=as_admin())
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a\n"}, call_id="w1"))
    step(fake_openai, call("write_file", {"path": "b.md", "content": "b\n"}, call_id="w2"))
    response = await send(client, planner, "write two")
    assert response.status_code == 201, response.text
    assert response.json()["notices"][-1]["code"] == "changes_limit"
    messages = (await detail(client, planner))["messages"]
    assert [m["turn_end"] for m in messages][-1] == "changes_limit"
    assert all(m["turn_end"] is None for m in messages[:-1])
