"""Upstream client unit tests: cap param naming, clamp math, auth header,
error mapping, timeout bounds, and error-body scrubbing. No app — functions
are called directly with a MockTransport-backed client."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import make_settings
from fake_openai import FakeOpenAI

from bungalow.config import load_settings
from bungalow.upstream import (
    CLAMP_FLOOR_TOKENS,
    CLAMP_MARGIN_TOKENS,
    CONNECT_TIMEOUT_S,
    DETAIL_MAX_CHARS,
    PROBE_TIMEOUT_S,
    UpstreamRejected,
    UpstreamTimeout,
    UpstreamUnreachable,
    chat_completion,
    chat_completion_stream,
    list_models,
    make_client,
)


def endpoint_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "ep1",
        "name": "test",
        "base_url": "http://llm.internal",
        "api_key": None,
        "output_cap_param": "max_tokens",
        "send_include_usage": True,
    }
    row.update(overrides)
    return row


def model_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "endpoint_id": "ep1",
        "model": "test-model",
        "enabled": True,
        "context_length": 8192,
        "vision": False,
        "max_output_tokens": 4096,
        "extended_max_output_tokens": 16384,
        "display_name": None,
    }
    row.update(overrides)
    return row


def client_for(transport: httpx.AsyncBaseTransport) -> httpx.AsyncClient:
    return make_client(make_settings(Path("/tmp/unused")), transport=transport)


@pytest.fixture
async def fake() -> FakeOpenAI:
    return FakeOpenAI(models=["m-a", "m-b"])


@pytest.fixture
async def client(fake: FakeOpenAI) -> AsyncIterator[httpx.AsyncClient]:
    async with client_for(fake.transport) as c:
        yield c


def raising_transport(exc_factory: Callable[[httpx.Request], Exception]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        raise exc_factory(request)

    return httpx.MockTransport(handle)


def responding_transport(status: int, body: str) -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(status, text=body))


MESSAGES = [{"role": "user", "content": "hello"}]


# --- list_models ---


async def test_list_models_returns_ids(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    assert await list_models(endpoint_row(), client=client) == ["m-a", "m-b"]
    assert fake.requests[-1].url == "http://llm.internal/v1/models"


async def test_list_models_bearer_header(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    await list_models(endpoint_row(api_key="k-123"), client=client)
    assert fake.requests[-1].headers["Authorization"] == "Bearer k-123"


async def test_list_models_no_bearer_without_key(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    await list_models(endpoint_row(), client=client)
    assert "Authorization" not in fake.requests[-1].headers


async def test_list_models_down_maps_to_unreachable(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    fake.down = True
    with pytest.raises(UpstreamUnreachable):
        await list_models(endpoint_row(), client=client)


async def test_list_models_error_status_maps_to_rejected() -> None:
    async with client_for(responding_transport(503, "overloaded")) as client:
        with pytest.raises(UpstreamRejected) as exc:
            await list_models(endpoint_row(), client=client)
    assert exc.value.status == 503


async def test_invalid_base_url_maps_to_unreachable(client: httpx.AsyncClient) -> None:
    # httpx.InvalidURL is NOT a TransportError; an unparseable stored base_url
    # must degrade like a down endpoint, never escape as a 500.
    bad = endpoint_row(base_url="http://[::1")
    with pytest.raises(UpstreamUnreachable):
        await list_models(bad, client=client)
    with pytest.raises(UpstreamUnreachable):
        await chat_completion(bad, model_row(), MESSAGES, client=client)


async def test_probe_timeout_is_short_and_per_request(fake: FakeOpenAI) -> None:
    """/v1/models probes must not inherit the (possibly infinite) generation
    timeout: one black-holed endpoint would stall the picker and every send.
    MockTransport enforces no timeouts, so assert what a real transport would
    enforce: the timeout attached to the outgoing request."""
    settings = make_settings(Path("/tmp/unused"), upstream_timeout_s=300.0)
    async with make_client(settings, transport=fake.transport) as client:
        await list_models(endpoint_row(), client=client)
        probe_timeout = fake.requests[-1].extensions["timeout"]
        assert set(probe_timeout.values()) == {PROBE_TIMEOUT_S}
        await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
        chat_timeout = fake.requests[-1].extensions["timeout"]
        assert chat_timeout["read"] == 300.0
        assert chat_timeout["connect"] == CONNECT_TIMEOUT_S


# --- timeout configuration (M1.5: default OFF) ---


def test_upstream_timeout_defaults_off() -> None:
    assert load_settings(env={}).upstream_timeout_s == 0.0


async def test_zero_timeout_means_no_read_timeout_but_fast_connect() -> None:
    """0 = no timeout anywhere except connect: a wedged generation is the
    user's call to Cancel, but a dead host must still fail fast."""
    settings = make_settings(Path("/tmp/unused"), upstream_timeout_s=0.0)
    async with make_client(settings) as client:
        assert client.timeout.read is None
        assert client.timeout.write is None
        assert client.timeout.pool is None
        assert client.timeout.connect == CONNECT_TIMEOUT_S


async def test_positive_timeout_is_per_phase_idle_gap() -> None:
    settings = make_settings(Path("/tmp/unused"), upstream_timeout_s=7.5)
    async with make_client(settings) as client:
        assert client.timeout.read == 7.5
        assert client.timeout.connect == CONNECT_TIMEOUT_S


async def test_zero_timeout_reaches_the_wire(fake: FakeOpenAI) -> None:
    # The request-level extension is what a real transport enforces.
    settings = make_settings(Path("/tmp/unused"), upstream_timeout_s=0.0)
    async with make_client(settings, transport=fake.transport) as client:
        await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
        chat_timeout = fake.requests[-1].extensions["timeout"]
        assert chat_timeout["read"] is None
        assert chat_timeout["connect"] == CONNECT_TIMEOUT_S


# --- chat_completion: request shape ---


async def test_cap_param_max_tokens(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    result = await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    body = fake.last_body()
    assert body["max_tokens"] == 4096
    assert "max_completion_tokens" not in body
    assert body["model"] == "test-model"
    assert body["messages"] == MESSAGES
    assert body["stream"] is False
    assert "stream_options" not in body  # usage capture is M4
    assert result == {"content": "ok", "reasoning": None, "finish_reason": "stop"}


async def test_cap_param_max_completion_tokens(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    endpoint = endpoint_row(output_cap_param="max_completion_tokens")
    await chat_completion(endpoint, model_row(), MESSAGES, client=client)
    body = fake.last_body()
    assert body["max_completion_tokens"] == 4096
    assert "max_tokens" not in body


async def test_chat_bearer_header(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    await chat_completion(endpoint_row(api_key="k-9"), model_row(), MESSAGES, client=client)
    assert fake.requests[-1].headers["Authorization"] == "Bearer k-9"
    await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    assert "Authorization" not in fake.requests[-1].headers


# --- chat_completion: clamp math ---


async def test_clamp_context_limited(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    # est tokens = 2000 // 4 = 500; 1000 - 500 - 256 = 244 < 4096
    messages = [{"role": "user", "content": "x" * 2000}]
    await chat_completion(endpoint_row(), model_row(context_length=1000), messages, client=client)
    assert fake.last_body()["max_tokens"] == 1000 - 500 - CLAMP_MARGIN_TOKENS


async def test_clamp_sums_all_messages(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    messages = [
        {"role": "user", "content": "a" * 400},
        {"role": "assistant", "content": "b" * 400},
        {"role": "user", "content": "c" * 400},
    ]  # est = 1200 // 4 = 300
    await chat_completion(endpoint_row(), model_row(context_length=2000), messages, client=client)
    assert fake.last_body()["max_tokens"] == 2000 - 300 - CLAMP_MARGIN_TOKENS


async def test_clamp_floor(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    # 300 - 500 - 256 is negative; the sent cap must still be the floor.
    messages = [{"role": "user", "content": "x" * 2000}]
    await chat_completion(endpoint_row(), model_row(context_length=300), messages, client=client)
    assert fake.last_body()["max_tokens"] == CLAMP_FLOOR_TOKENS


async def test_clamp_prefers_configured_cap_when_room(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    await chat_completion(endpoint_row(), model_row(max_output_tokens=512), MESSAGES, client=client)
    assert fake.last_body()["max_tokens"] == 512


# --- chat_completion: error mapping ---


async def test_connect_error_maps_to_unreachable(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    fake.down = True
    with pytest.raises(UpstreamUnreachable):
        await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)


async def test_timeout_maps_to_upstream_timeout() -> None:
    # The timeout SUBTYPE must survive the wrap: the send route names the
    # timeout to the user, while every UpstreamUnreachable handler still fits.
    transport = raising_transport(lambda request: httpx.ReadTimeout("too slow", request=request))
    async with client_for(transport) as client:
        with pytest.raises(UpstreamTimeout):
            await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    assert issubclass(UpstreamTimeout, UpstreamUnreachable)


async def test_nonstream_wallclock_bound_is_gone() -> None:
    """M1.5 removed chat_completion's asyncio wall-clock bound (the function
    is probe/tool-only now; sends always stream). A body whose TOTAL time far
    exceeds upstream_timeout_s, delivered in short trickles, must complete —
    under the M1 code this raised UpstreamTimeout at ~the configured bound."""
    payload = json.dumps(
        {
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "slow ok"},
                    "finish_reason": "stop",
                }
            ]
        }
    ).encode()
    pieces = [payload[i : i + 10] for i in range(0, len(payload), 10)]

    class _TricklingBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for piece in pieces:  # each gap far below any per-read timeout
                await asyncio.sleep(0.01)
                yield piece

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, stream=_TricklingBody())
    )
    settings = make_settings(Path("/tmp/unused"), upstream_timeout_s=0.05)
    start = asyncio.get_running_loop().time()
    async with make_client(settings, transport=transport) as client:
        result = await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    elapsed = asyncio.get_running_loop().time() - start
    assert result["content"] == "slow ok"
    assert elapsed > 0.05  # provably longer than the old wall-clock bound


async def test_http_error_maps_to_rejected(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    fake.fail_status = 404
    with pytest.raises(UpstreamRejected) as exc:
        await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    assert exc.value.status == 404
    assert "scripted failure" in exc.value.detail


async def test_finish_reason_passthrough(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    fake.script("truncated answer", finish_reason="length")
    result = await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    assert result == {"content": "truncated answer", "reasoning": None, "finish_reason": "length"}


# --- the fake's hanging-stream hook (M1.5 cancel tests build on this) ---


async def test_fake_event_gated_delta_parks_the_stream(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    """An asyncio.Event delta parks the fake's stream until set: the consumer
    is provably alive mid-stream, not done — the state the routes cancel
    tests need to cancel deterministically."""
    gate = asyncio.Event()
    fake.script_stream(["one", gate, "two"])
    events: list[dict[str, Any]] = []

    async def consume() -> None:
        async for event in chat_completion_stream(
            endpoint_row(),
            model_row(),
            MESSAGES,
            client=client,
            reasoning_enabled=False,
            long_response=False,
        ):
            events.append(event)

    task = asyncio.create_task(consume())
    for _ in range(20):
        await asyncio.sleep(0)
    assert events == [{"type": "content", "text": "one"}]
    assert not task.done()

    gate.set()
    await asyncio.wait_for(task, timeout=1)
    assert events[-1]["type"] == "done"
    assert events[-1]["content"] == "onetwo"


# --- always-stream loud failure: an endpoint that cannot stream (M1.5) ---


async def collect_stream_events(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    return [
        event
        async for event in chat_completion_stream(
            endpoint_row(),
            model_row(),
            MESSAGES,
            client=client,
            reasoning_enabled=False,
            long_response=False,
        )
    ]


async def test_stream_request_answered_with_buffered_json_is_rejected() -> None:
    """PLAN non-goal: an endpoint that ignores stream:true and answers a plain
    JSON completion must fail LOUDLY — before this guard the zero data: lines
    relayed as a clean EMPTY done that the send route persisted as success."""
    payload = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "buffered reply"},
                "finish_reason": "stop",
            }
        ]
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    events: list[dict[str, Any]] = []
    async with client_for(transport) as client:
        with pytest.raises(UpstreamRejected) as exc:
            async for event in chat_completion_stream(
                endpoint_row(),
                model_row(),
                MESSAGES,
                client=client,
                reasoning_enabled=False,
                long_response=False,
            ):
                events.append(event)
    assert exc.value.status == 200
    assert "did not stream" in exc.value.detail
    assert events == []  # raised pre-yield: the documented first-__anext__ contract


async def test_stream_sse_headers_but_no_data_frames_is_rejected() -> None:
    """The belt for shims that send SSE headers over a frameless body: a real
    stream always carries at least one data: line (role/finish/[DONE])."""
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=b": ping\n\nretry: 1000\n\n",
        )
    )
    async with client_for(transport) as client:
        with pytest.raises(UpstreamRejected) as exc:
            await collect_stream_events(client)
    assert exc.value.status == 200
    assert "did not stream" in exc.value.detail


async def test_stream_sse_content_type_with_charset_still_streams() -> None:
    """Control: a genuine SSE response streams — and a charset parameter on
    the Content-Type must not trip the non-SSE guard."""
    body = (
        b'data: {"choices": [{"index": 0, "delta": {"content": "hi"}}]}\n\n'
        b'data: {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}\n\n'
        b"data: [DONE]\n\n"
    )
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream; charset=utf-8"},
            content=body,
        )
    )
    async with client_for(transport) as client:
        events = await collect_stream_events(client)
    assert events == [
        {"type": "content", "text": "hi"},
        {"type": "done", "content": "hi", "reasoning": None, "finish_reason": "stop"},
    ]


# --- scrubbing ---


async def test_detail_truncated_to_200_chars() -> None:
    async with client_for(responding_transport(400, "e" * 1000)) as client:
        with pytest.raises(UpstreamRejected) as exc:
            await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    assert len(exc.value.detail) <= DETAIL_MAX_CHARS
    assert exc.value.detail == "e" * DETAIL_MAX_CHARS


async def test_detail_dropped_when_body_echoes_message() -> None:
    secret = "my very private prompt text"
    body = f'{{"error": "invalid input: {secret} (rejected)"}}'
    async with client_for(responding_transport(400, body)) as client:
        with pytest.raises(UpstreamRejected) as exc:
            await chat_completion(
                endpoint_row(),
                model_row(),
                [{"role": "user", "content": secret}],
                client=client,
            )
    assert secret not in exc.value.detail
    assert "invalid input" not in exc.value.detail  # dropped entirely, not redacted


async def test_detail_dropped_when_body_echoes_message_json_escaped() -> None:
    # Real JSON error bodies quote the prompt ESCAPED (\n, \"), which a
    # verbatim substring check misses.
    secret = 'line one\nwith a "quoted" bit'
    body = '{"error": "invalid prompt: line one\\nwith a \\"quoted\\" bit"}'
    async with client_for(responding_transport(400, body)) as client:
        with pytest.raises(UpstreamRejected) as exc:
            await chat_completion(
                endpoint_row(),
                model_row(),
                [{"role": "user", "content": secret}],
                client=client,
            )
    assert "line one" not in exc.value.detail
    assert "quoted" not in exc.value.detail
    assert "invalid prompt" not in exc.value.detail  # dropped entirely


async def test_detail_dropped_when_any_message_echoed() -> None:
    secret = "earlier turn contents"
    body = f"upstream exploded while reading: {secret}"
    messages = [
        {"role": "user", "content": secret},
        {"role": "assistant", "content": "fine"},
        {"role": "user", "content": "and now?"},
    ]
    async with client_for(responding_transport(500, body)) as client:
        with pytest.raises(UpstreamRejected) as exc:
            await chat_completion(endpoint_row(), model_row(), messages, client=client)
    assert secret not in exc.value.detail
    assert "exploded" not in exc.value.detail
