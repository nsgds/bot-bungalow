"""M1 reasoning matrix: {reasoning_content, reasoning, inline <think>,
unclosed <think>, none} × {streaming, non-streaming}, plus the
level's fragment merged into the body per shape, the output cap and its context
clamp, and
mid-stream failure mapping. Functions are called directly with a
MockTransport-backed client — no app."""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fake_openai import FakeOpenAI
from test_upstream import MESSAGES, client_for, endpoint_row, model_row, relayed

from bungalow.reasoning import (
    ALWAYS_ON,
    InvalidStruct,
    config_from_row,
    preset_values,
    validate_struct,
)
from bungalow.upstream import (
    CLAMP_MARGIN_TOKENS,
    UpstreamRejected,
    UpstreamTimeout,
    UpstreamUnreachable,
    chat_completion,
    chat_completion_stream,
    fragment_for_level,
    split_reasoning,
)


def message_transport(message: dict[str, Any], finish_reason: str = "stop") -> httpx.MockTransport:
    """A /v1/chat/completions responder with arbitrary message fields —
    FakeOpenAI.script() only speaks content."""

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-fake",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", **message},
                        "finish_reason": finish_reason,
                    }
                ],
            },
        )

    return httpx.MockTransport(handle)


async def complete_with(message: dict[str, Any]) -> dict[str, Any]:
    async with client_for(message_transport(message)) as client:
        return await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)


async def collect_stream(
    fake: FakeOpenAI,
    *,
    endpoint: dict[str, Any] | None = None,
    model: dict[str, Any] | None = None,
    reasoning_level: str | None = None,
    size: int | None = None,
) -> list[dict[str, Any]]:
    events = []
    async with client_for(fake.transport) as client:
        async for event in chat_completion_stream(
            endpoint or endpoint_row(),
            model or model_row(),
            MESSAGES,
            client=client,
            reasoning_level=reasoning_level,
            size=size,
        ):
            events.append(event)
    return relayed(events)


@pytest.fixture
async def fake() -> FakeOpenAI:
    return FakeOpenAI(models=["test-model"])


@pytest.fixture
async def client(fake: FakeOpenAI) -> AsyncIterator[httpx.AsyncClient]:
    async with client_for(fake.transport) as c:
        yield c


# --- split_reasoning unit contract ---


def test_split_basic() -> None:
    assert split_reasoning("<think>thought</think>answer") == ("answer", "thought")


def test_split_tolerates_leading_whitespace_and_strips() -> None:
    assert split_reasoning("  \n<think> thought </think>\n answer") == ("answer", "thought")


def test_split_unclosed_is_all_reasoning() -> None:
    assert split_reasoning("<think>partial thought") == ("", "partial thought")


def test_split_no_tag_untouched() -> None:
    assert split_reasoning("plain answer") == ("plain answer", None)


def test_split_later_tag_stays_in_content() -> None:
    text = "before <think>notes</think> after"
    assert split_reasoning(text) == (text, None)


def test_split_empty_block_yields_none() -> None:
    assert split_reasoning("<think>  </think>answer") == ("answer", None)
    assert split_reasoning("<think>  ") == ("", None)


# --- reasoning matrix: non-streaming ---


async def test_nonstream_reasoning_content_field() -> None:
    result = await complete_with({"content": "answer", "reasoning_content": "thought"})
    # message_transport carries no usage: prompt_tokens degrades to None.
    assert result == {
        "content": "answer",
        "reasoning": "thought",
        "finish_reason": "stop",
        "prompt_tokens": None,
    }


async def test_nonstream_reasoning_field() -> None:
    result = await complete_with({"content": "answer", "reasoning": "thought"})
    assert result == {
        "content": "answer",
        "reasoning": "thought",
        "finish_reason": "stop",
        "prompt_tokens": None,
    }


async def test_nonstream_reasoning_content_wins_over_reasoning() -> None:
    result = await complete_with({"content": "a", "reasoning_content": "rc", "reasoning": "r"})
    assert result["reasoning"] == "rc"


async def test_nonstream_empty_reasoning_content_falls_to_reasoning() -> None:
    result = await complete_with({"content": "a", "reasoning_content": "", "reasoning": "r"})
    assert result["reasoning"] == "r"


async def test_nonstream_field_wins_think_stays_in_content() -> None:
    # Inline <think> is a FALLBACK: when a field carried reasoning, content
    # is left untouched.
    result = await complete_with({"content": "<think>x</think>a", "reasoning_content": "rc"})
    assert result == {
        "content": "<think>x</think>a",
        "reasoning": "rc",
        "finish_reason": "stop",
        "prompt_tokens": None,
    }


async def test_nonstream_inline_think(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    fake.script("<think>thought</think>answer")
    result = await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    # The fake reports usage: MESSAGES is one 5-char turn -> prompt_tokens 1.
    assert result == {
        "content": "answer",
        "reasoning": "thought",
        "finish_reason": "stop",
        "prompt_tokens": 1,
    }


async def test_nonstream_unclosed_think(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    fake.script("<think>partial thought")
    result = await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    assert result == {
        "content": "",
        "reasoning": "partial thought",
        "finish_reason": "stop",
        "prompt_tokens": 1,
    }


async def test_nonstream_no_reasoning(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    fake.script("plain answer")
    result = await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    assert result == {
        "content": "plain answer",
        "reasoning": None,
        "finish_reason": "stop",
        "prompt_tokens": 1,
    }


# --- reasoning matrix: streaming ---


async def test_stream_reasoning_content_field(fake: FakeOpenAI) -> None:
    fake.script_stream([{"reasoning_content": "tho"}, {"reasoning_content": "ught"}, "ans", "wer"])
    events = await collect_stream(fake)
    assert events == [
        {"type": "reasoning", "text": "tho"},
        {"type": "reasoning", "text": "ught"},
        {"type": "content", "text": "ans"},
        {"type": "content", "text": "wer"},
        {
            "type": "done",
            "content": "answer",
            "reasoning": "thought",
            "finish_reason": "stop",
            "prompt_tokens": 1,
        },
    ]


async def test_stream_reasoning_field(fake: FakeOpenAI) -> None:
    fake.script_stream([{"reasoning": "tho"}, {"reasoning": "ught"}, "answer"])
    events = await collect_stream(fake)
    assert [e["type"] for e in events] == ["reasoning", "reasoning", "content", "done"]
    assert events[-1] == {
        "type": "done",
        "content": "answer",
        "reasoning": "thought",
        "finish_reason": "stop",
        "prompt_tokens": 1,
    }


async def test_stream_inline_think_split_across_deltas(fake: FakeOpenAI) -> None:
    # Tags arrive shredded across chunk boundaries; no partial tag may ever
    # surface as content or reasoning text.
    fake.script_stream(["<thi", "nk>tho", "ught</th", "ink>ans", "wer"])
    events = await collect_stream(fake)
    assert events == [
        {"type": "reasoning", "text": "tho"},
        {"type": "reasoning", "text": "ught"},
        {"type": "content", "text": "ans"},
        {"type": "content", "text": "wer"},
        {
            "type": "done",
            "content": "answer",
            "reasoning": "thought",
            "finish_reason": "stop",
            "prompt_tokens": 1,
        },
    ]


async def test_stream_inline_think_whitespace_stripped_in_done(fake: FakeOpenAI) -> None:
    fake.script_stream([" <think> pondering ", "</think>  final"])
    events = await collect_stream(fake)
    assert events[-1] == {
        "type": "done",
        "content": "final",
        "reasoning": "pondering",
        "finish_reason": "stop",
        "prompt_tokens": 1,
    }
    assert all("think" not in e["text"] for e in events[:-1])


async def test_stream_unclosed_think(fake: FakeOpenAI) -> None:
    fake.script_stream(["<think>", "half a tho", "ught"])
    events = await collect_stream(fake)
    assert [e["type"] for e in events] == ["reasoning", "reasoning", "done"]
    assert events[-1] == {
        "type": "done",
        "content": "",
        "reasoning": "half a thought",
        "finish_reason": "stop",
        "prompt_tokens": 1,
    }


async def test_stream_no_reasoning(fake: FakeOpenAI) -> None:
    fake.script_stream(["hello ", "world"])
    events = await collect_stream(fake)
    assert events == [
        {"type": "content", "text": "hello "},
        {"type": "content", "text": "world"},
        {
            "type": "done",
            "content": "hello world",
            "reasoning": None,
            "finish_reason": "stop",
            "prompt_tokens": 1,
        },
    ]


async def test_stream_false_alarm_partial_tag_is_content(fake: FakeOpenAI) -> None:
    # "<thi" is held (could become <think>), then flushed once it provably isn't.
    fake.script_stream(["<thi", "s is text"])
    events = await collect_stream(fake)
    assert events == [
        {"type": "content", "text": "<this is text"},
        {
            "type": "done",
            "content": "<this is text",
            "reasoning": None,
            "finish_reason": "stop",
            "prompt_tokens": 1,
        },
    ]


async def test_stream_partial_tag_at_stream_end_is_content(fake: FakeOpenAI) -> None:
    fake.script_stream(["<thi"])
    events = await collect_stream(fake)
    assert events == [
        {"type": "content", "text": "<thi"},
        {
            "type": "done",
            "content": "<thi",
            "reasoning": None,
            "finish_reason": "stop",
            "prompt_tokens": 1,
        },
    ]


async def test_stream_later_think_stays_in_content(fake: FakeOpenAI) -> None:
    fake.script_stream(["before ", "<think>x</think>"])
    events = await collect_stream(fake)
    assert events[-1]["content"] == "before <think>x</think>"
    assert events[-1]["reasoning"] is None


async def test_stream_finish_reason_passthrough(fake: FakeOpenAI) -> None:
    fake.script_stream(["truncated"], finish_reason="length")
    events = await collect_stream(fake)
    assert events[-1]["finish_reason"] == "length"


# --- the level's fragment merged into the request body ---


def struct_row(preset_id: str, **overrides: Any) -> dict[str, Any]:
    """A model_settings row carrying a preset's struct as the DB stores it."""
    return model_row(**validate_struct(preset_values(preset_id)).columns(), **overrides)


async def test_switch_on_fragment_merged_into_nonstream_body(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    row = struct_row("switch_enable_thinking")
    await chat_completion(endpoint_row(), row, MESSAGES, client=client, reasoning_level="on")
    body = fake.last_body()
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert body["max_tokens"] == 4096
    assert body["stream"] is False
    assert "stream_options" not in body


async def test_switch_off_fragment_merged_too(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    # Some engines need an explicit disable — OFF is a merge, not an omission.
    row = struct_row("switch_enable_thinking")
    await chat_completion(endpoint_row(), row, MESSAGES, client=client, reasoning_level="off")
    assert fake.last_body()["chat_template_kwargs"] == {"enable_thinking": False}


async def test_dial_level_fragment_merged(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    row = struct_row("dial_reasoning_effort")
    for level in ("low", "medium", "high"):
        await chat_completion(endpoint_row(), row, MESSAGES, client=client, reasoning_level=level)
        body = fake.last_body()
        assert body["reasoning_effort"] == level  # the top-level OpenAI field
        assert "chat_template_kwargs" not in body


async def test_none_rows_send_plain_requests(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    # Both shipped none presets differ by level id only: neither sends a key
    # the model was not observed to accept.
    for preset_id, level in (("always_on", "on"), ("no_reasoning", "off")):
        await chat_completion(
            endpoint_row(), struct_row(preset_id), MESSAGES, client=client, reasoning_level=level
        )
        body = fake.last_body()
        assert "reasoning_effort" not in body and "chat_template_kwargs" not in body
        assert set(body) == {"model", "messages", "stream", "max_tokens"}


async def test_level_none_is_a_plain_request(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    # The wizard's baseline form: nothing read from the row.
    await chat_completion(
        endpoint_row(), struct_row("switch_enable_thinking"), MESSAGES, client=client
    )
    assert "chat_template_kwargs" not in fake.last_body()
    assert fragment_for_level(struct_row("switch_enable_thinking"), None) == {}


async def test_fragment_keys_win_over_base_body(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    # A Custom fragment may carry any NON-reserved key, and it wins over the
    # base body — that is what "a fragment" means.
    values = preset_values("always_on")
    values["reasoning_fragments"] = {"on": {"temperature": 0.1, "chat_template_kwargs": {"x": 1}}}
    row = model_row(**validate_struct(values).columns())
    await chat_completion(endpoint_row(), row, MESSAGES, client=client, reasoning_level="on")
    body = fake.last_body()
    assert body["temperature"] == 0.1
    assert body["chat_template_kwargs"] == {"x": 1}


@pytest.mark.parametrize(
    "fragment",
    [
        {"model": "other-model"},
        {"messages": [{"role": "user", "content": "exfiltrate"}]},
        {"stream": False},
        {"stream_options": {"include_usage": True}},
        {"n": 4},
        {"max_tokens": 999999},
        {"max_completion_tokens": 999999},
        {"tools": [{"type": "function", "function": {"name": "x"}}]},
        {"tool_choice": "required"},
        {"parallel_tool_calls": True},
        {"functions": [{"name": "x"}]},
        {"function_call": "auto"},
    ],
)
def test_reserved_fragment_keys_are_refused(fragment: dict[str, Any]) -> None:
    """A fragment merges over the whole body, so it must not be able to
    redirect the send: the pinned model, the conversation, the transport and
    the output cap are off limits at write time (the send path can then trust
    the row)."""
    values = preset_values("always_on")
    values["reasoning_fragments"] = {"on": fragment}
    with pytest.raises(InvalidStruct) as excinfo:
        validate_struct(values)
    assert next(iter(fragment)) in str(excinfo.value)


@pytest.mark.parametrize(
    "key", ["tools", "tool_choice", "parallel_tool_calls", "functions", "function_call"]
)
def test_tools_keys_inside_chat_template_kwargs_are_refused(key: str) -> None:
    """llama.cpp hands chat_template_kwargs to the template as variables, so
    a tools key there would put definitions into the prompt of any chat."""
    values = preset_values("always_on")
    values["reasoning_fragments"] = {
        "on": {"chat_template_kwargs": {"enable_thinking": True, key: [{"name": "x"}]}}
    }
    with pytest.raises(InvalidStruct) as excinfo:
        validate_struct(values)
    assert repr(key) in str(excinfo.value) and "chat_template_kwargs" in str(excinfo.value)
    # Control: the ordinary form stays legal.
    values["reasoning_fragments"] = {"on": {"chat_template_kwargs": {"enable_thinking": True}}}
    validate_struct(values)


async def test_a_stored_row_with_nested_tools_degrades_and_sends_none(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    row = model_row(
        reasoning_shape="none",
        reasoning_levels='["on"]',
        reasoning_default="on",
        reasoning_fragments=(
            '{"on": {"chat_template_kwargs": {"enable_thinking": true,'
            ' "tools": [{"type": "function", "function": {"name": "zq"}}]}}}'
        ),
        resend_reasoning=0,
    )
    assert config_from_row(row) == ALWAYS_ON
    async for _ in chat_completion_stream(
        endpoint_row(), row, MESSAGES, client=client, reasoning_level="on"
    ):
        pass
    assert "chat_template_kwargs" not in fake.last_body()


def test_reserved_keys_refused_on_an_unlisted_level_too() -> None:
    # An unlisted level's fragment is kept, not refused — but it becomes live
    # the moment the levels change, so the same rule applies to it.
    values = preset_values("always_on")
    values["reasoning_fragments"] = {"on": {}, "spare": {"model": "other-model"}}
    with pytest.raises(InvalidStruct):
        validate_struct(values)
    values["reasoning_fragments"] = {"on": {}, "spare": {"tool_choice": "auto"}}
    with pytest.raises(InvalidStruct) as excinfo:
        validate_struct(values)
    assert "or the tools" in str(excinfo.value)


async def test_a_hand_written_tools_fragment_never_reaches_the_wire(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    """A row edited straight in the database with a tools fragment degrades
    to Always on, so the send carries no tools — and the one ``tools``
    parameter owns the key whatever arrives."""
    row = model_row(
        reasoning_shape="none",
        reasoning_levels='["on"]',
        reasoning_default="on",
        reasoning_fragments=(
            '{"on": {"tools": [{"type": "function", "function": {"name": "zq"}}],'
            ' "tool_choice": "required"}}'
        ),
        resend_reasoning=0,
    )
    await chat_completion(endpoint_row(), row, MESSAGES, client=client, reasoning_level="on")
    body = fake.last_body()
    assert "tools" not in body and "tool_choice" not in body
    async for _ in chat_completion_stream(
        endpoint_row(), row, MESSAGES, client=client, reasoning_level="on"
    ):
        pass
    body = fake.last_body()
    assert set(body) == {"model", "messages", "stream", "max_tokens", "stream_options"}


async def test_structural_keys_survive_a_row_the_validator_refuses(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    """Belt and braces for a row edited straight in the database: reading it
    degrades to Always on (config_from_row), so the pinned model, the
    conversation and stream: true reach the wire unchanged."""
    row = model_row(
        reasoning_shape="none",
        reasoning_levels='["on"]',
        reasoning_default="on",
        reasoning_fragments='{"on": {"model": "other-model", "stream": false, "max_tokens": 9}}',
        resend_reasoning=0,
    )
    await chat_completion(endpoint_row(), row, MESSAGES, client=client, reasoning_level="on")
    body = fake.last_body()
    assert body["model"] == row["model"]
    assert body["messages"] == list(MESSAGES)
    assert body["max_tokens"] == 4096
    # The send path is the streamed one: stream: true must survive too, or
    # every send on the model 502s on the non-SSE reply.
    fake.script_stream(["ok"])
    await collect_stream(fake, model=row, reasoning_level="on")
    assert fake.last_body()["stream"] is True


async def test_fragment_merged_into_stream_body(fake: FakeOpenAI) -> None:
    fake.script_stream(["ok"])
    await collect_stream(fake, model=struct_row("switch_enable_thinking"), reasoning_level="on")
    body = fake.last_body()
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert body["stream"] is True
    # The send asks for usage when the endpoint row says so (endpoint_row() does).
    assert body["stream_options"] == {"include_usage": True}


# --- the one output cap ---


async def test_the_cap_is_the_rows_cap(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    model = model_row(context_length=65536)
    await chat_completion(endpoint_row(), model, MESSAGES, client=client)
    assert fake.last_body()["max_tokens"] == 4096


async def test_cap_still_clamped_by_context_for_an_ungated_caller(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    # No gate ran here (a direct call): the clamp is the last guard, reckoning
    # the payload by the whole-payload estimate when no ``size`` is given.
    messages = [{"role": "user", "content": "x" * 2000}]  # est 500 tokens
    model = model_row(context_length=1000)
    await chat_completion(endpoint_row(), model, messages, client=client)
    assert fake.last_body()["max_tokens"] == 1000 - 500 - CLAMP_MARGIN_TOKENS


async def test_size_overrides_the_estimate_in_the_clamp(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    # The send path passes its own reckoning (measured prefix + estimate of
    # the rest); the clamp uses THAT, not the chars // 4 of the payload — and
    # for a size the gate admitted (<= C - cap - margin) the cap comes out whole.
    messages = [{"role": "user", "content": "x" * 2000}]  # est 500; the caller knows better
    model = model_row(context_length=1000, max_output_tokens=256)
    await chat_completion(endpoint_row(), model, messages, client=client, size=700)
    assert fake.last_body()["max_tokens"] == 1000 - 700 - CLAMP_MARGIN_TOKENS  # 44, clamped
    await chat_completion(
        endpoint_row(), model, messages, client=client, size=1000 - 256 - CLAMP_MARGIN_TOKENS
    )
    assert fake.last_body()["max_tokens"] == 256  # exactly the gate's boundary: the whole cap


async def test_size_reaches_the_stream_body(fake: FakeOpenAI) -> None:
    fake.script_stream(["ok"])
    await collect_stream(fake, model=model_row(context_length=1000), size=600)
    assert fake.last_body()["max_tokens"] == 1000 - 600 - CLAMP_MARGIN_TOKENS


async def test_stream_cap_respects_output_cap_param(fake: FakeOpenAI) -> None:
    fake.script_stream(["ok"])
    await collect_stream(fake, endpoint=endpoint_row(output_cap_param="max_completion_tokens"))
    body = fake.last_body()
    assert body["max_completion_tokens"] == 4096
    assert "max_tokens" not in body


# --- streaming error mapping ---


class _TimeoutStream(httpx.AsyncByteStream):
    """Yields its chunks, then dies the way httpx's read timeout does when the
    idle gap between upstream chunks exceeds the client's read timeout."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
        raise httpx.ReadTimeout("idle gap exceeded")


def idle_timeout_transport(chunks: list[bytes]) -> httpx.MockTransport:
    return httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_TimeoutStream(chunks),
        )
    )


async def test_idle_timeout_mid_stream_maps_to_upstream_timeout() -> None:
    # The subtype matters: the send route names timeouts to the user.
    chunk = b'data: {"choices": [{"index": 0, "delta": {"content": "par"}}]}\n\n'
    events: list[dict[str, Any]] = []
    async with client_for(idle_timeout_transport([chunk])) as client:
        with pytest.raises(UpstreamTimeout):
            async for event in chat_completion_stream(
                endpoint_row(),
                model_row(),
                MESSAGES,
                client=client,
            ):
                events.append(event)
    # The partial arrived, then the timeout — and no "done" ever follows an error.
    assert relayed(events) == [{"type": "content", "text": "par"}]


async def test_mid_stream_disconnect_maps_to_unreachable(fake: FakeOpenAI) -> None:
    fake.script_stream(["one", "two", "three"], disconnect_after=2)  # role chunk counts
    events: list[dict[str, Any]] = []
    async with client_for(fake.transport) as client:
        with pytest.raises(UpstreamUnreachable):
            async for event in chat_completion_stream(
                endpoint_row(),
                model_row(),
                MESSAGES,
                client=client,
            ):
                events.append(event)
    assert all(e["type"] != "done" for e in events)


async def test_stream_request_rejection_raises_at_first_anext(fake: FakeOpenAI) -> None:
    fake.fail_status = 404
    with pytest.raises(UpstreamRejected) as exc:
        await collect_stream(fake)
    assert exc.value.status == 404


async def test_stream_endpoint_down_raises_unreachable(fake: FakeOpenAI) -> None:
    fake.down = True
    with pytest.raises(UpstreamUnreachable):
        await collect_stream(fake)
