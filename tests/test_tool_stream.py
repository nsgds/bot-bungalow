"""Tool calls on the wire: the ``tools`` field on the request (after the
fragment and ``extra_body``, never empty, never a choice, keys sorted), the
streamed-call accumulator (keyed by index, llama.cpp's name regrowth,
OpenAI-style fragments, the bounds), ``started`` at the first chunk, the
new keys on ``done``, ``step_calls`` over its whole table with the stored
form of each call, and the estimators that count tools."""

import asyncio
import json
import string
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fake_openai import FakeOpenAI
from test_upstream import MESSAGES, client_for, endpoint_row, model_row

from bungalow import upstream
from bungalow.upstream import (
    CUT,
    TOOL_ARGUMENTS_MAX_CHARS,
    TOOL_CALLS_ACCUMULATED_MAX,
    _request_body,
    chat_completion_stream,
    est_prompt_tokens,
    probe_stream,
    prompt_size,
    result_tokens,
    step_calls,
)

TOOL = {
    "type": "function",
    "function": {
        "name": "read_file",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        "description": "Read a file.",
    },
}


def call_delta(
    index: int | None = 0,
    *,
    call_id: str | None = None,
    name: str | None = None,
    arguments: str | None = None,
) -> dict[str, Any]:
    function: dict[str, Any] = {}
    if name is not None:
        function["name"] = name
    if arguments is not None:
        function["arguments"] = arguments
    delta: dict[str, Any] = {"function": function}
    if index is not None:
        delta["index"] = index
    if call_id is not None:
        delta["id"] = call_id
        delta["type"] = "function"
    return {"tool_calls": [delta]}


async def stream(fake: FakeOpenAI, **kwargs: Any) -> list[dict[str, Any]]:
    async with client_for(fake.transport) as client:
        return [
            event
            async for event in chat_completion_stream(
                endpoint_row(), model_row(), MESSAGES, client=client, **kwargs
            )
        ]


async def done_of(fake: FakeOpenAI, **kwargs: Any) -> dict[str, Any]:
    events = await stream(fake, **kwargs)
    assert events[-1]["type"] == "done"
    return events[-1]


@pytest.fixture
def fake() -> FakeOpenAI:
    return FakeOpenAI(models=["m"])


# --- the request ------------------------------------------------------------------


def body_with(**kwargs: Any) -> dict[str, Any]:
    return _request_body(
        endpoint_row(), model_row(), MESSAGES, stream=True, reasoning_level=None, **kwargs
    )


def test_tools_go_last_and_own_their_keys() -> None:
    body = body_with(
        tools=[TOOL],
        extra_body={"tools": [{"type": "function"}], "tool_choice": "required"},
    )
    assert body["tools"] == [TOOL]
    assert "tool_choice" not in body and "parallel_tool_calls" not in body
    # Without the parameter, nothing an extra body names reaches the wire.
    plain = body_with(
        extra_body={
            "tools": [TOOL],
            "tool_choice": "auto",
            "parallel_tool_calls": True,
            "functions": [],
            "function_call": "auto",
        }
    )
    assert not set(upstream.TOOL_BODY_KEYS) & set(plain)
    # Control: the extra body's other keys still land.
    assert body_with(extra_body={"top_k": 3})["top_k"] == 3
    # Nor inside chat_template_kwargs, which a template reads as variables;
    # the caller's object is copied, not changed.
    kwargs = {"enable_thinking": True, **{key: [TOOL] for key in upstream.TOOL_BODY_KEYS}}
    nested = body_with(tools=[TOOL], extra_body={"chat_template_kwargs": kwargs})
    assert nested["chat_template_kwargs"] == {"enable_thinking": True}
    assert nested["tools"] == [TOOL]
    assert set(kwargs) == {"enable_thinking", *upstream.TOOL_BODY_KEYS}


@pytest.mark.parametrize("tools", [None, [], ()])
def test_no_tools_means_no_tools_key(tools: Any) -> None:
    assert set(body_with(tools=tools)) == {"model", "messages", "stream", "max_tokens"}


def test_definitions_are_serialised_with_sorted_keys() -> None:
    body = body_with(tools=[TOOL])
    text = json.dumps(body["tools"])
    assert text == json.dumps(body["tools"], sort_keys=True)
    assert json.dumps(TOOL) != json.dumps(TOOL, sort_keys=True)  # the input wasn't


async def test_the_stream_sends_tools_and_never_a_choice(fake: FakeOpenAI) -> None:
    await stream(fake, tools=[TOOL])
    sent = fake.last_body()
    assert sent["tools"] == json.loads(json.dumps([TOOL], sort_keys=True))
    assert "tool_choice" not in sent and "parallel_tool_calls" not in sent
    await stream(fake)
    assert "tools" not in fake.last_body()


async def test_the_probe_sends_tools_too(fake: FakeOpenAI) -> None:
    async with client_for(fake.transport) as client:
        await probe_stream(endpoint_row(), model_row(), MESSAGES, client=client, tools=[TOOL])
    assert fake.last_body()["tools"][0]["function"]["name"] == "read_file"
    assert "tool_choice" not in fake.last_body()


# --- the accumulator ----------------------------------------------------------------


async def test_calls_accumulate_by_index_across_interleaved_deltas(fake: FakeOpenAI) -> None:
    fake.script_stream(
        [
            call_delta(0, call_id="a", name="read_file", arguments='{"pa'),
            call_delta(1, call_id="b", name="list_files", arguments="{"),
            call_delta(0, arguments='th": "x"}'),
            call_delta(1, arguments="}"),
        ],
        finish_reason="tool_calls",
    )
    done = await done_of(fake)
    assert done["tool_calls"] == [
        {
            "index": 0,
            "id": "a",
            "name": "read_file",
            "arguments": '{"path": "x"}',
            "oversize": False,
        },
        {"index": 1, "id": "b", "name": "list_files", "arguments": "{}", "oversize": False},
    ]
    assert done["finish_raw"] == "tool_calls"
    assert done["content"] == ""


async def test_a_missing_index_joins_the_call_by_id_or_the_last_one(fake: FakeOpenAI) -> None:
    fake.script_stream(
        [
            call_delta(None, call_id="a", name="read_file", arguments='{"path"'),
            call_delta(None, arguments=': "x"}'),
            call_delta(None, call_id="b", name="list_files", arguments="{"),
            call_delta(None, call_id="a", arguments=""),
            call_delta(None, call_id="b", arguments="}"),
        ],
        finish_reason="tool_calls",
    )
    calls = (await done_of(fake))["tool_calls"]
    assert [(c["id"], c["name"], c["arguments"]) for c in calls] == [
        ("a", "read_file", '{"path": "x"}'),
        ("b", "list_files", "{}"),
    ]


async def test_a_grown_name_replaces_and_a_fragment_appends(fake: FakeOpenAI) -> None:
    fake.script_stream(
        [
            # llama.cpp re-sends the whole name as its parser grows it.
            call_delta(0, call_id="a", name="read_f"),
            call_delta(0, name="read_file"),
            # OpenAI-style: the name arrives in pieces.
            call_delta(1, call_id="b", name="search_"),
            call_delta(1, name="files"),
        ],
        finish_reason="tool_calls",
    )
    calls = (await done_of(fake))["tool_calls"]
    assert [c["name"] for c in calls] == ["read_file", "search_files"]


async def test_the_last_non_empty_id_wins(fake: FakeOpenAI) -> None:
    fake.script_stream(
        [call_delta(0, call_id="first", name="read_file"), call_delta(0, call_id="second")],
        finish_reason="tool_calls",
    )
    assert (await done_of(fake))["tool_calls"][0]["id"] == "second"


async def test_calls_past_the_bound_are_not_kept(fake: FakeOpenAI) -> None:
    count = TOOL_CALLS_ACCUMULATED_MAX + 3
    fake.script_stream(
        [call_delta(i, call_id=f"c{i}", name="read_file", arguments="{}") for i in range(count)],
        finish_reason="tool_calls",
    )
    calls = (await done_of(fake))["tool_calls"]
    assert [c["index"] for c in calls] == list(range(TOOL_CALLS_ACCUMULATED_MAX))


async def test_oversize_arguments_keep_a_prefix_only(fake: FakeOpenAI) -> None:
    piece = "x" * 10_000
    deltas: list[Any] = [call_delta(0, call_id="a", name="read_file", arguments='{"path": "')]
    deltas += [
        call_delta(0, arguments=piece) for _ in range(TOOL_ARGUMENTS_MAX_CHARS // 10_000 + 1)
    ]
    deltas.append(call_delta(0, arguments='"}'))
    fake.script_stream(deltas, finish_reason="tool_calls")
    (call,) = (await done_of(fake))["tool_calls"]
    assert call["oversize"] is True
    assert len(call["arguments"]) == upstream.RAW_ARGUMENTS_MAX_CHARS
    (stored,) = step_calls({"tool_calls": [call], "finish_raw": "tool_calls"}).calls
    assert (stored.arguments, stored.parsed, stored.oversize) == ("{}", None, True)
    assert stored.raw_arguments is not None and stored.raw_arguments.startswith('{"path": "x')


# --- started and done ---------------------------------------------------------------


async def test_started_arrives_at_the_first_chunk_of_a_tool_only_step(fake: FakeOpenAI) -> None:
    gate = asyncio.Event()
    fake.script_stream(
        [call_delta(0, call_id="a", name="list_files", arguments="{}"), gate],
        finish_reason="tool_calls",
    )
    seen: list[dict[str, Any]] = []

    async def consume() -> None:
        async with client_for(fake.transport) as client:
            async for event in chat_completion_stream(
                endpoint_row(), model_row(), MESSAGES, client=client
            ):
                seen.append(event)

    task = asyncio.create_task(consume())
    for _ in range(50):
        await asyncio.sleep(0)
        if seen:
            break
    # Parked at the gate after the calls: nothing relayable arrived, yet the
    # response is known to be open.
    assert seen == [{"type": "started"}]
    gate.set()
    await asyncio.wait_for(task, timeout=2)
    assert [event["type"] for event in seen] == ["started", "done"]


async def test_started_comes_once_and_first(fake: FakeOpenAI) -> None:
    fake.script_stream([{"reasoning_content": "hm"}, "answer"])
    events = await stream(fake)
    assert [event["type"] for event in events] == ["started", "reasoning", "content", "done"]


async def test_done_carries_the_finish_usage_and_cap(fake: FakeOpenAI) -> None:
    fake.script_stream(["ok"], finish_reason="length", completion_tokens=77)
    done = await done_of(fake, size=100)
    assert done["finish_reason"] == "length" and done["finish_raw"] == "length"
    assert done["completion_tokens"] == 77
    assert done["output_cap"] == fake.last_body()["max_tokens"]
    assert done["tool_calls"] == []


async def test_a_stream_that_just_ends_has_no_finish_raw(fake: FakeOpenAI) -> None:
    fake.script_stream(
        [call_delta(0, call_id="a", name="read_file", arguments="{}")],
        finish_reason=None,
        done_frame=False,
    )
    done = await done_of(fake)
    # What is persisted says it was cut off; what the loop reads, nothing.
    assert done["finish_reason"] == CUT
    assert done["finish_raw"] is None
    assert step_calls(done).cut


async def test_the_cap_is_read_back_under_the_endpoints_parameter(fake: FakeOpenAI) -> None:
    endpoint = {**endpoint_row(), "output_cap_param": "max_completion_tokens"}
    async with client_for(fake.transport) as client:
        events = [
            event
            async for event in chat_completion_stream(
                endpoint, model_row(), MESSAGES, client=client
            )
        ]
    assert events[-1]["output_cap"] == fake.last_body()["max_completion_tokens"]


async def test_the_probe_returns_what_step_calls_reads(fake: FakeOpenAI) -> None:
    fake.script_stream(
        [call_delta(0, call_id="a", name="get_code_word", arguments='{"reason": "r"}')],
        finish_reason="tool_calls",
        completion_tokens=9,
    )
    async with client_for(fake.transport) as client:
        result = await probe_stream(
            endpoint_row(), model_row(), MESSAGES, client=client, include_usage=True, output_cap=64
        )
    assert result["finish_raw"] == "tool_calls" and result["finish_reason"] == "tool_calls"
    assert (result["completion_tokens"], result["output_cap"]) == (9, 64)
    decided = step_calls(result)
    assert decided.outcome == "calls"
    assert decided.calls[0].parsed == {"reason": "r"}


# --- step_calls -----------------------------------------------------------------------


def done(
    calls: list[dict[str, Any]], finish: str | None = "tool_calls", **extra: Any
) -> dict[str, Any]:
    return {"tool_calls": calls, "finish_raw": finish, **extra}


def raw_call(
    index: int = 0,
    call_id: str = "call_1",
    name: str = "read_file",
    arguments: str = '{"path": "a"}',
) -> dict[str, Any]:
    return {"index": index, "id": call_id, "name": name, "arguments": arguments, "oversize": False}


@pytest.mark.parametrize(
    ("finish", "extra", "outcome"),
    [
        ("tool_calls", {}, "calls"),
        # An engine sending stop with calls is accepted.
        ("stop", {}, "calls"),
        ("length", {}, "cut"),
        (None, {}, "cut"),
        # vLLM: tool_calls whatever the real finish; usage shows the cap reached.
        ("tool_calls", {"completion_tokens": 100, "output_cap": 100}, "cut"),
        ("tool_calls", {"completion_tokens": 120, "output_cap": 100}, "cut"),
        ("tool_calls", {"completion_tokens": 99, "output_cap": 100}, "calls"),
        # Without usage a cut can't be seen: the calls run.
        ("tool_calls", {"completion_tokens": None, "output_cap": 100}, "calls"),
    ],
)
def test_step_calls_table(finish: str | None, extra: dict[str, Any], outcome: str) -> None:
    assert step_calls(done([raw_call()], finish, **extra)).outcome == outcome


def test_no_calls_is_final_whatever_the_finish() -> None:
    for finish in ("stop", "length", None, "tool_calls"):
        decided = step_calls(done([], finish))
        assert decided.final and decided.calls == ()


def test_arguments_are_replayable_or_empty_object() -> None:
    cases = {
        '{"path": "a"}': ('{"path": "a"}', None, {"path": "a"}),
        '{"path": "a"': ("{}", '{"path": "a"', None),
        "[1]": ("{}", "[1]", None),
        '"x"': ("{}", '"x"', None),
        "3": ("{}", "3", None),
        "": ("{}", "", None),
    }
    for raw, (arguments, raw_arguments, parsed) in cases.items():
        (call,) = step_calls(done([raw_call(arguments=raw)])).calls
        assert (call.arguments, call.raw_arguments, call.parsed) == (
            arguments,
            raw_arguments,
            parsed,
        )
        assert "raw_arguments" in call.stored() or raw_arguments is None


def test_arguments_nested_past_the_bound_are_malformed() -> None:
    def nested(depth: int) -> str:
        # The object is level 1, each list one more.
        return '{"path": ' + "[" * (depth - 1) + '"a"' + "]" * (depth - 1) + "}"

    bound = upstream.TOOL_ARGUMENTS_MAX_DEPTH
    (kept,) = step_calls(done([raw_call(arguments=nested(bound))])).calls
    assert kept.parsed is not None and kept.raw_arguments is None
    for depth in (bound + 1, 2000):
        (call,) = step_calls(done([raw_call(arguments=nested(depth))])).calls
        assert (call.arguments, call.parsed) == ("{}", None)
        assert call.raw_arguments == nested(depth)[: upstream.RAW_ARGUMENTS_MAX_CHARS]


def test_raw_arguments_are_cleaned_and_clipped() -> None:
    raw = "\x00{bad\u202e\ud800" + "y" * 5000
    (call,) = step_calls(done([raw_call(arguments=raw)])).calls
    assert call.raw_arguments is not None
    assert call.raw_arguments.startswith("{bad\ufffd")
    assert len(call.raw_arguments) == upstream.RAW_ARGUMENTS_MAX_CHARS


def test_names_missing_or_odd_are_made_storable() -> None:
    calls = step_calls(
        done(
            [
                raw_call(0, "a", ""),
                raw_call(1, "b", "read_file"),
                raw_call(2, "c", "zq\u202e evil\x07name" + "n" * 100),
                raw_call(3, "d", "\u200b\ud800"),
                raw_call(4, "e", "read_file\n"),
            ]
        )
    ).calls
    assert calls[0].name == "unknown"
    assert calls[1].name == "read_file"
    assert calls[2].name.startswith("zq evilname") and len(calls[2].name) == 64
    assert calls[3].name == "\ufffd"
    assert calls[4].name == "read_file"


def test_ids_are_kept_only_when_well_formed_and_unused() -> None:
    calls = step_calls(
        done(
            [
                raw_call(0, "keep_me-1.x"),
                raw_call(1, "keep_me-1.x"),  # repeated within the step
                raw_call(2, ""),
                raw_call(3, "has space"),
                raw_call(4, "x" * 65),
                raw_call(5, "used-before"),
                raw_call(6, "abc\n"),
            ]
        ),
        used_ids={"used-before"},
    ).calls
    assert calls[0].id == "keep_me-1.x"
    fresh = [call.id for call in calls[1:]]
    assert all(call_id.startswith("call_") and len(call_id) == 29 for call_id in fresh)
    assert len({calls[0].id, *fresh}) == 7


# --- estimation ------------------------------------------------------------------------


def test_the_estimate_counts_tool_calls() -> None:
    plain = [{"role": "assistant", "content": ""}]
    with_call = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c", "type": "function", "function": {"name": "abcd", "arguments": "x" * 36}}
            ],
        },
        {"role": "tool", "tool_call_id": "c", "name": "abcd", "content": "y" * 40},
    ]
    assert est_prompt_tokens(plain) == 0
    assert est_prompt_tokens(with_call) == (4 + 36 + 40) // 4


def test_prompt_size_with_tools_and_a_tail() -> None:
    messages = [
        {"role": "user", "content": "u" * 400},
        {"role": "assistant", "content": "a" * 40},
        {"role": "user", "content": "v" * 40},
    ]
    whole = est_prompt_tokens(messages)
    assert prompt_size(messages, None) == whole
    assert prompt_size(messages, None, tools_tokens=500) == whole + 500
    # The measured prefix plus the tail — or the whole estimate, whichever is larger.
    assert prompt_size(messages, 1000) == 1000 + 20
    assert prompt_size(messages, 1000, tools_tokens=500) == 1020
    assert prompt_size(messages, 10, tools_tokens=500) == whole + 500
    assert prompt_size(messages, 1000, tail_tokens=3) == 1003


def test_result_tokens_counts_wide_characters_digits_and_punctuation_whole() -> None:
    assert result_tokens("") == 0
    assert result_tokens("abcd") == 1
    assert result_tokens("abcde") == 2
    assert result_tokens("ab cd  \n") == 2  # whitespace at a quarter
    assert result_tokens("é" * 8) == 2  # below U+0300
    assert result_tokens("²" * 8) == 2  # a digit, but not ASCII
    assert result_tokens("日本語") == 3
    assert result_tokens("ab日") == 2
    assert result_tokens("😀") == 1
    assert result_tokens("2026") == 4
    assert result_tokens('{"a":1}') == 7
    assert result_tokens("abcd,1.5") == 5
    every = string.digits + string.punctuation
    assert result_tokens(every) == len(every)
    assert result_tokens(string.ascii_letters) == 13


# --- the fake's strict replay ----------------------------------------------------------


async def test_strict_replay_refuses_what_the_engines_refuse(fake: FakeOpenAI) -> None:
    fake.strict_replay = True

    def history(name: str, arguments: str) -> list[dict[str, Any]]:
        return [
            {"role": "user", "content": "q"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c",
                        "type": "function",
                        "function": {"name": name, "arguments": arguments},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c", "name": name, "content": "r"},
        ]

    async with client_for(fake.transport) as client:
        for name, arguments, ok in (
            ("read_file", "{}", True),
            ("read_file", '{"path"', False),
            ("read_file", "[1]", False),
            ("", "{}", False),
        ):
            try:
                async for _ in chat_completion_stream(
                    endpoint_row(), model_row(), history(name, arguments), client=client
                ):
                    pass
            except upstream.UpstreamRejected as exc:
                assert not ok and exc.status == 400
            else:
                assert ok


# --- line ends, and what only looks like one ----------------------------------------


class Pieces(httpx.AsyncByteStream):
    def __init__(self, body: bytes, size: int) -> None:
        self.body, self.size = body, size

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for at in range(0, len(self.body), self.size):
            yield self.body[at : at + self.size]


@pytest.mark.parametrize("size", [1, 2, 3, 7, 4096])
@pytest.mark.parametrize("end", ["\n", "\r\n"])
async def test_a_reply_keeps_every_character_whatever_the_chunks(size: int, end: str) -> None:
    said = "one\u2028two\u2029three\u0085four\x0bfive\x1csix — 王 😀"
    frames = [
        {"choices": [{"delta": {"content": part}}]} for part in (said[:9], said[9:20], said[20:])
    ]
    frames.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    body = "".join(f"data: {json.dumps(f, ensure_ascii=False)}{end}{end}" for f in frames)
    body += f"data: [DONE]{end}{end}"

    def respond(_request: httpx.Request) -> httpx.Response:
        headers = {"content-type": "text/event-stream"}
        return httpx.Response(200, headers=headers, stream=Pieces(body.encode(), size))

    async with client_for(httpx.MockTransport(respond)) as client:
        events = [
            event
            async for event in chat_completion_stream(
                endpoint_row(), model_row(), MESSAGES, client=client
            )
        ]
    assert events[-1]["content"] == said
    assert events[-1]["finish_reason"] == "stop"


async def test_a_last_line_without_an_end_is_read() -> None:
    body = b'data: {"choices": [{"delta": {"content": "whole"}, "finish_reason": "stop"}]}'

    def respond(_request: httpx.Request) -> httpx.Response:
        headers = {"content-type": "text/event-stream"}
        return httpx.Response(200, headers=headers, stream=Pieces(body, 5))

    async with client_for(httpx.MockTransport(respond)) as client:
        events = [
            event
            async for event in chat_completion_stream(
                endpoint_row(), model_row(), MESSAGES, client=client
            )
        ]
    assert events[-1]["content"] == "whole"
