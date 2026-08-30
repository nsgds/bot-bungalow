"""M1 reasoning matrix: {reasoning_content, reasoning, inline <think>,
unclosed <think>, none} × {streaming, non-streaming}, plus fragment
resolution/merge, extended-cap selection, and mid-stream failure mapping.
Functions are called directly with a MockTransport-backed client — no app."""

import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fake_openai import FakeOpenAI
from test_upstream import MESSAGES, client_for, endpoint_row, model_row

from bungalow.upstream import (
    CLAMP_MARGIN_TOKENS,
    UpstreamRejected,
    UpstreamTimeout,
    UpstreamUnreachable,
    chat_completion,
    chat_completion_stream,
    resolve_fragments,
    split_reasoning,
)

FRAGMENT = '{"chat_template_kwargs": {"enable_thinking": true}}'
FRAGMENT_KEYS = {"chat_template_kwargs": {"enable_thinking": True}}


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
    reasoning_enabled: bool = False,
    long_response: bool = False,
) -> list[dict[str, Any]]:
    events = []
    async with client_for(fake.transport) as client:
        async for event in chat_completion_stream(
            endpoint or endpoint_row(),
            model or model_row(),
            MESSAGES,
            client=client,
            reasoning_enabled=reasoning_enabled,
            long_response=long_response,
        ):
            events.append(event)
    return events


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
    assert result == {"content": "answer", "reasoning": "thought", "finish_reason": "stop"}


async def test_nonstream_reasoning_field() -> None:
    result = await complete_with({"content": "answer", "reasoning": "thought"})
    assert result == {"content": "answer", "reasoning": "thought", "finish_reason": "stop"}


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
    assert result == {"content": "<think>x</think>a", "reasoning": "rc", "finish_reason": "stop"}


async def test_nonstream_inline_think(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    fake.script("<think>thought</think>answer")
    result = await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    assert result == {"content": "answer", "reasoning": "thought", "finish_reason": "stop"}


async def test_nonstream_unclosed_think(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    fake.script("<think>partial thought")
    result = await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    assert result == {"content": "", "reasoning": "partial thought", "finish_reason": "stop"}


async def test_nonstream_no_reasoning(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    fake.script("plain answer")
    result = await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    assert result == {"content": "plain answer", "reasoning": None, "finish_reason": "stop"}


# --- reasoning matrix: streaming ---


async def test_stream_reasoning_content_field(fake: FakeOpenAI) -> None:
    fake.script_stream([{"reasoning_content": "tho"}, {"reasoning_content": "ught"}, "ans", "wer"])
    events = await collect_stream(fake)
    assert events == [
        {"type": "reasoning", "text": "tho"},
        {"type": "reasoning", "text": "ught"},
        {"type": "content", "text": "ans"},
        {"type": "content", "text": "wer"},
        {"type": "done", "content": "answer", "reasoning": "thought", "finish_reason": "stop"},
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
        {"type": "done", "content": "answer", "reasoning": "thought", "finish_reason": "stop"},
    ]


async def test_stream_inline_think_whitespace_stripped_in_done(fake: FakeOpenAI) -> None:
    fake.script_stream([" <think> pondering ", "</think>  final"])
    events = await collect_stream(fake)
    assert events[-1] == {
        "type": "done",
        "content": "final",
        "reasoning": "pondering",
        "finish_reason": "stop",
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
    }


async def test_stream_no_reasoning(fake: FakeOpenAI) -> None:
    fake.script_stream(["hello ", "world"])
    events = await collect_stream(fake)
    assert events == [
        {"type": "content", "text": "hello "},
        {"type": "content", "text": "world"},
        {"type": "done", "content": "hello world", "reasoning": None, "finish_reason": "stop"},
    ]


async def test_stream_false_alarm_partial_tag_is_content(fake: FakeOpenAI) -> None:
    # "<thi" is held (could become <think>), then flushed once it provably isn't.
    fake.script_stream(["<thi", "s is text"])
    events = await collect_stream(fake)
    assert events == [
        {"type": "content", "text": "<this is text"},
        {"type": "done", "content": "<this is text", "reasoning": None, "finish_reason": "stop"},
    ]


async def test_stream_partial_tag_at_stream_end_is_content(fake: FakeOpenAI) -> None:
    fake.script_stream(["<thi"])
    events = await collect_stream(fake)
    assert events == [
        {"type": "content", "text": "<thi"},
        {"type": "done", "content": "<thi", "reasoning": None, "finish_reason": "stop"},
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


# --- fragment resolution ---


def test_fragment_endpoint_default_used_when_override_null() -> None:
    endpoint = endpoint_row(reasoning_on_json=FRAGMENT, reasoning_off_json="{}")
    model = model_row(reasoning_on_json=None, reasoning_off_json=None)
    assert resolve_fragments(endpoint, model, True) == FRAGMENT_KEYS
    assert resolve_fragments(endpoint, model, False) == {}


def test_fragment_off_column_selected_when_disabled() -> None:
    endpoint = endpoint_row(reasoning_on_json="{}", reasoning_off_json='{"off": 1}')
    assert resolve_fragments(endpoint, model_row(), False) == {"off": 1}


def test_fragment_model_override_wins() -> None:
    endpoint = endpoint_row(reasoning_on_json='{"from": "endpoint"}')
    model = model_row(reasoning_on_json='{"from": "model"}')
    assert resolve_fragments(endpoint, model, True) == {"from": "model"}


def test_fragment_missing_columns_are_inert() -> None:
    # M0-shaped rows without the columns behave like the shipped '{}' default.
    assert resolve_fragments(endpoint_row(), model_row(), True) == {}
    assert resolve_fragments(endpoint_row(), model_row(), False) == {}


def test_fragment_invalid_json_yields_empty_and_one_scrubbed_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_fragment = '{"broken": unparseable'
    endpoint = endpoint_row(reasoning_on_json=secret_fragment)
    with caplog.at_level(logging.WARNING, logger="bungalow"):
        assert resolve_fragments(endpoint, model_row(), True) == {}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "unparseable" not in message  # metadata only, never the fragment text
    assert "endpoint" in message and "reasoning_on_json" in message


def test_fragment_empty_string_override_does_not_inherit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # NULL is the ONLY inherit signal; '' is invalid JSON → {} + warning,
    # never the endpoint value.
    endpoint = endpoint_row(reasoning_on_json=FRAGMENT)
    model = model_row(id="ms-1", reasoning_on_json="")
    with caplog.at_level(logging.WARNING, logger="bungalow"):
        assert resolve_fragments(endpoint, model, True) == {}
    assert any("model_settings" in r.getMessage() for r in caplog.records)


def test_fragment_non_object_json_yields_empty(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="bungalow"):
        assert resolve_fragments(endpoint_row(reasoning_on_json='["x"]'), model_row(), True) == {}
        assert resolve_fragments(endpoint_row(reasoning_on_json='"x"'), model_row(), True) == {}
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


# --- fragment merge into the request body ---


async def test_fragment_merged_into_nonstream_body(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    endpoint = endpoint_row(reasoning_on_json=FRAGMENT)
    await chat_completion(endpoint, model_row(), MESSAGES, client=client, reasoning_enabled=True)
    body = fake.last_body()
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert body["max_tokens"] == 4096
    assert body["stream"] is False
    assert "stream_options" not in body


async def test_off_fragment_merged_too(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    # Some engines need an explicit disable — OFF is a merge, not an omission.
    endpoint = endpoint_row(reasoning_off_json='{"enable_thinking": false}')
    await chat_completion(endpoint, model_row(), MESSAGES, client=client, reasoning_enabled=False)
    assert fake.last_body()["enable_thinking"] is False


async def test_fragment_keys_win_over_base_body(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    endpoint = endpoint_row(reasoning_on_json='{"max_tokens": 99}')
    await chat_completion(endpoint, model_row(), MESSAGES, client=client, reasoning_enabled=True)
    assert fake.last_body()["max_tokens"] == 99


async def test_fragment_merged_into_stream_body(fake: FakeOpenAI) -> None:
    fake.script_stream(["ok"])
    await collect_stream(
        fake, endpoint=endpoint_row(reasoning_on_json=FRAGMENT), reasoning_enabled=True
    )
    body = fake.last_body()
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert body["stream"] is True
    assert "stream_options" not in body  # never, in any toggle state — usage capture is M4


# --- extended vs standard cap selection ---


async def test_standard_cap_when_long_response_off(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    model = model_row(context_length=65536)
    await chat_completion(endpoint_row(), model, MESSAGES, client=client, long_response=False)
    assert fake.last_body()["max_tokens"] == 4096


async def test_extended_cap_when_long_response_on(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    model = model_row(context_length=65536)
    await chat_completion(endpoint_row(), model, MESSAGES, client=client, long_response=True)
    assert fake.last_body()["max_tokens"] == 16384


async def test_extended_cap_still_clamped_by_context(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    messages = [{"role": "user", "content": "x" * 2000}]  # est 500 tokens
    model = model_row(context_length=1000)
    await chat_completion(endpoint_row(), model, messages, client=client, long_response=True)
    assert fake.last_body()["max_tokens"] == 1000 - 500 - CLAMP_MARGIN_TOKENS


async def test_extended_cap_in_stream_body(fake: FakeOpenAI) -> None:
    fake.script_stream(["ok"])
    await collect_stream(fake, model=model_row(context_length=65536), long_response=True)
    assert fake.last_body()["max_tokens"] == 16384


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
                reasoning_enabled=False,
                long_response=False,
            ):
                events.append(event)
    # The partial arrived, then the timeout — and no "done" ever follows an error.
    assert events == [{"type": "content", "text": "par"}]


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
                reasoning_enabled=False,
                long_response=False,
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
