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

from bungalow import upstream
from bungalow.attachments import IMAGE_TOKEN_ESTIMATE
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
    _BodyStream,
    _scrub_shape,
    _SSEChunks,
    chat_completion,
    chat_completion_stream,
    est_prompt_tokens,
    list_models,
    make_client,
    probe_stream,
    prompt_size,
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
    assert "stream_options" not in body  # a buffered completion carries usage unasked
    # Prompt_tokens from the body's usage (the fake counts chars // 4).
    assert result == {
        "content": "ok",
        "reasoning": None,
        "finish_reason": "stop",
        "prompt_tokens": 1,
    }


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


def image_part(payload_chars: int = 4) -> dict[str, Any]:
    return {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64," + "A" * payload_chars},
    }


async def test_clamp_counts_content_parts(fake: FakeOpenAI, client: httpx.AsyncClient) -> None:
    """M2: a content-parts message sums its text parts and charges each image
    a fixed IMAGE_TOKEN_ESTIMATE — the clamp must not treat an image as free,
    and must not count its data URL as text either (a megabyte of base64 is
    not a megabyte of prompt)."""
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "x" * 2000}, image_part()]},
        {"role": "assistant", "content": "y" * 400},
    ]  # (2000 + 400) // 4 = 600 text tokens, plus one image
    assert est_prompt_tokens(messages) == 600 + IMAGE_TOKEN_ESTIMATE
    huge = [{"role": "user", "content": [image_part(payload_chars=1_000_000)]}]
    assert est_prompt_tokens(huge) == IMAGE_TOKEN_ESTIMATE
    assert est_prompt_tokens([{"role": "user", "content": "x" * 2000}]) == 500  # unchanged

    await chat_completion(endpoint_row(), model_row(context_length=3000), messages, client=client)
    expected = 3000 - (600 + IMAGE_TOKEN_ESTIMATE) - CLAMP_MARGIN_TOKENS
    assert fake.last_body()["max_tokens"] == expected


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

    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=_TricklingBody()))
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
    assert result == {
        "content": "truncated answer",
        "reasoning": None,
        "finish_reason": "length",
        "prompt_tokens": 1,
    }


# chat_completion_stream's internal ``started`` and the keys ``done`` carries
# for the tool loop are pinned in test_tool_stream.py; the suites here pin
# the rest of the vocabulary.
LOOP_DONE_KEYS = ("finish_raw", "completion_tokens", "output_cap", "tool_calls")


def relayed(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for event in events:
        if event["type"] == "started":
            continue
        if event["type"] == "done":
            event = {key: value for key, value in event.items() if key not in LOOP_DONE_KEYS}
        out.append(event)
    return out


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
        ):
            events.append(event)

    task = asyncio.create_task(consume())
    for _ in range(20):
        await asyncio.sleep(0)
    assert relayed(events) == [{"type": "content", "text": "one"}]
    assert not task.done()

    gate.set()
    await asyncio.wait_for(task, timeout=1)
    assert events[-1]["type"] == "done"
    assert events[-1]["content"] == "onetwo"


# --- always-stream loud failure: an endpoint that cannot stream ---


async def collect_stream_events(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    return relayed(
        [
            event
            async for event in chat_completion_stream(
                endpoint_row(),
                model_row(),
                MESSAGES,
                client=client,
            )
        ]
    )


async def test_stream_request_answered_with_buffered_json_is_rejected() -> None:
    """A non-goal, never a fallback: an endpoint that ignores stream:true and
    answers a plain JSON completion must fail LOUDLY — before this guard the
    zero data: lines relayed as a clean EMPTY done that the send route
    persisted as success."""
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
        {
            "type": "done",
            "content": "hi",
            "reasoning": None,
            "finish_reason": "stop",
            "prompt_tokens": None,  # no usage frame in this body
        },
    ]


# --- M4: timeout classification, the gateway code, usage capture ---


async def test_list_models_read_timeout_is_an_inconclusive_timeout() -> None:
    """The probe reached the host and it went quiet: UpstreamTimeout with
    ``connect`` False, which the availability table reads as inconclusive.
    Before M4 this collapsed into UpstreamUnreachable and a slow listing hid
    a healthy model from the picker."""
    for exc_type in (httpx.ReadTimeout, httpx.PoolTimeout, httpx.WriteTimeout):
        transport = raising_transport(lambda request, t=exc_type: t("slow", request=request))
        async with client_for(transport) as client:
            with pytest.raises(UpstreamTimeout) as info:
                await list_models(endpoint_row(), client=client)
        assert info.value.connect is False


async def test_list_models_connect_failures_are_unreachable(fake: FakeOpenAI) -> None:
    """The host never answered — a connect timeout, a refused connection, an
    unparseable URL — is definitive: plain UpstreamUnreachable, not the
    timeout subtype the table treats as inconclusive."""
    transport = raising_transport(lambda request: httpx.ConnectTimeout("dead", request=request))
    async with client_for(transport) as client:
        with pytest.raises(UpstreamUnreachable) as info:
            await list_models(endpoint_row(), client=client)
    assert not isinstance(info.value, UpstreamTimeout)
    fake.down = True
    fake.down_exc = httpx.ConnectTimeout
    async with client_for(fake.transport) as client:
        with pytest.raises(UpstreamUnreachable) as info:
            await list_models(endpoint_row(), client=client)
    assert not isinstance(info.value, UpstreamTimeout)


async def test_chat_timeouts_carry_the_connect_flag() -> None:
    """Both chat paths: a connect timeout is ``connect=True`` (never
    answered), a read timeout ``connect=False`` (reached, then quiet)."""
    for exc_type, connect in ((httpx.ConnectTimeout, True), (httpx.ReadTimeout, False)):
        transport = raising_transport(lambda request, t=exc_type: t("t", request=request))
        async with client_for(transport) as client:
            with pytest.raises(UpstreamTimeout) as info:
                await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
            assert info.value.connect is connect
            with pytest.raises(UpstreamTimeout) as info:
                async for _ in chat_completion_stream(
                    endpoint_row(), model_row(), MESSAGES, client=client
                ):
                    pass
            assert info.value.connect is connect


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ('{"error": {"code": "model_not_running", "message": "x"}}', "model_not_running"),
        ('{"error": {"code": "upstream_timeout"}}', "upstream_timeout"),
        ('{"error": {"message": "no code"}}', None),
        ('{"error": "flat"}', None),
        ("Service Unavailable", None),
        ('{"error": {"code": 503}}', None),
        ('{"error": {"code": "has spaces in it"}}', None),
        ('{"error": {"code": "' + "x" * 65 + '"}}', None),
        ('{"error": {"code": "router_busy\\n"}}', None),
    ],
)
async def test_rejected_carries_the_body_code_as_a_token(body: str, code: str | None) -> None:
    """``UpstreamRejected.code`` is ``error.code`` when the body is that
    JSON shape AND the value is an identifier token; anything else — no
    code, a non-string, a phrase, an over-long string — is None, so the
    field can never carry body text."""
    async with client_for(responding_transport(503, body)) as client:
        with pytest.raises(UpstreamRejected) as info:
            await list_models(endpoint_row(), client=client)
        assert info.value.code == code
        with pytest.raises(UpstreamRejected) as info:
            await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
        assert info.value.code == code
        with pytest.raises(UpstreamRejected) as info:
            async for _ in chat_completion_stream(
                endpoint_row(), model_row(), MESSAGES, client=client
            ):
                pass
        assert info.value.code == code


async def test_a_context_refusal_is_known_by_its_name_never_its_wording() -> None:
    """llama.cpp names the refusal in ``error.type`` (``code`` is the number
    400); OpenAI in ``error.code``. A message naming the window is not read."""
    body = (
        '{"error": {"code": 400, "message": "the request exceeds the available context size",'
        ' "type": "exceed_context_size_error", "n_prompt_tokens": 9000, "n_ctx": 8192}}'
    )
    async with client_for(responding_transport(400, body)) as client:
        with pytest.raises(UpstreamRejected) as info:
            await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    assert (info.value.code, info.value.error_type) == (None, "exceed_context_size_error")
    assert upstream.context_refusal(info.value)
    assert upstream.context_refusal(UpstreamRejected(400, "x", "context_length_exceeded"))
    assert not upstream.context_refusal(
        UpstreamRejected(400, "This model's maximum context length is 8192 tokens.")
    )
    assert not upstream.context_refusal(UpstreamRejected(400, "x", None, "BadRequestError"))
    assert not upstream.context_refusal(UpstreamRejected(500, "x", "context_length_exceeded"))


async def test_stream_asks_for_usage_and_reads_the_trailing_frame(fake: FakeOpenAI) -> None:
    """The send path: ``stream_options.include_usage`` goes out when the
    endpoint's ``send_include_usage`` is set, and the trailing empty-choices
    usage frame is read for ``prompt_tokens`` on ``done`` WITHOUT becoming
    an event or content — the assembled content is exactly the deltas."""
    fake.script_stream(["ok"])
    async with client_for(fake.transport) as client:
        events = [
            e
            async for e in chat_completion_stream(
                endpoint_row(), model_row(), MESSAGES, client=client
            )
        ]
    assert fake.last_body()["stream_options"] == {"include_usage": True}
    assert relayed(events) == [
        {"type": "content", "text": "ok"},
        {
            "type": "done",
            "content": "ok",
            "reasoning": None,
            "finish_reason": "stop",
            "prompt_tokens": 1,  # "hello" // 4
        },
    ]


async def test_stream_usage_withheld_or_untyped_is_none(fake: FakeOpenAI) -> None:
    """Defined degradation: a shim that ignores ``include_usage`` yields
    ``prompt_tokens`` None (the meter falls back to estimates); so does a
    usage object whose count is not an int, is negative, or is too large for
    SQLite's INTEGER (JSON has no integer ceiling, and such a value would
    abort the assistant row's INSERT past the persistence barrier) — the
    endpoint's JSON is its own."""
    fake.stream_usage = False
    fake.script_stream(["ok"])
    async with client_for(fake.transport) as client:
        events = await collect_stream_events(client)
    assert events[-1]["prompt_tokens"] is None
    fake.stream_usage = True
    for bad in ("12", 12.0, True, None, 2**70, -1, 2**63):
        fake.usage_extra = {"prompt_tokens": bad}
        fake.script_stream(["ok"])
        async with client_for(fake.transport) as client:
            events = await collect_stream_events(client)
            buffered = await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
        assert events[-1]["prompt_tokens"] is None, bad
        assert buffered["prompt_tokens"] is None, bad
    # The control the range check must not swallow: the largest count SQLite
    # can store is still a count.
    fake.usage_extra = {"prompt_tokens": 2**63 - 1}
    fake.script_stream(["ok"])
    async with client_for(fake.transport) as client:
        events = await collect_stream_events(client)
        buffered = await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    assert events[-1]["prompt_tokens"] == 2**63 - 1
    assert buffered["prompt_tokens"] == 2**63 - 1


async def test_stream_endpoint_flag_off_sends_no_stream_options_but_reads_unsolicited(
    fake: FakeOpenAI,
) -> None:
    """The per-endpoint off-switch (for shims that reject the key) drops
    ``stream_options``; a frame the engine volunteers anyway is still read —
    it is real data."""
    endpoint = endpoint_row(send_include_usage=0)
    fake.script_stream(["ok"])
    async with client_for(fake.transport) as client:
        events = [
            e async for e in chat_completion_stream(endpoint, model_row(), MESSAGES, client=client)
        ]
    assert "stream_options" not in fake.last_body()
    assert events[-1]["prompt_tokens"] is None
    fake.stream_usage_unsolicited = True
    fake.script_stream(["ok"])
    async with client_for(fake.transport) as client:
        events = [
            e async for e in chat_completion_stream(endpoint, model_row(), MESSAGES, client=client)
        ]
    assert "stream_options" not in fake.last_body()
    assert events[-1]["prompt_tokens"] == 1


# --- scrubbing ---


async def test_detail_truncated_to_200_chars() -> None:
    async with client_for(responding_transport(400, "e" * 1000)) as client:
        with pytest.raises(UpstreamRejected) as exc:
            await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    assert len(exc.value.detail) <= DETAIL_MAX_CHARS
    assert exc.value.detail == "e" * DETAIL_MAX_CHARS


async def test_detail_falls_back_to_a_truncated_reason_phrase() -> None:
    """An empty body falls back to the status line's reason phrase, which h11
    accepts by the kilobyte — the cap covers that path too, so a caller that
    parses the line (the context probe's engine hint) sees at most 200 chars."""
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            400, text="", extensions={"reason_phrase": b"maximum context length is " + b"9" * 5000}
        )
    )
    async with client_for(transport) as client:
        with pytest.raises(UpstreamRejected) as exc:
            await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
    assert len(exc.value.detail) == DETAIL_MAX_CHARS
    assert exc.value.detail.startswith("maximum context length is 9")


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


async def test_detail_dropped_when_body_echoes_a_text_part() -> None:
    """M2: the scrubber reads the text parts of a content-parts message too —
    a vision engine rejecting a request can echo the caption back."""
    secret = "the caption of my private photo"
    body = f'{{"error": "bad request: {secret}"}}'
    messages = [{"role": "user", "content": [{"type": "text", "text": secret}, image_part()]}]
    async with client_for(responding_transport(400, body)) as client:
        with pytest.raises(UpstreamRejected) as exc:
            await chat_completion(endpoint_row(), model_row(), messages, client=client)
    assert secret not in exc.value.detail
    assert "bad request" not in exc.value.detail  # dropped entirely


async def test_the_streamed_path_scrubs_an_echoed_text_part_too() -> None:
    """M8.10: both callers drop the real messages behind the encoder and keep
    only ``_scrub_shape`` — text fragments, no image parts — so an engine
    echoing the caption in a 400 is still blanked on the streamed path."""
    secret = "the caption of my private photo"
    body = f'{{"error": "bad request: {secret}"}}'
    messages = [{"role": "user", "content": [{"type": "text", "text": secret}, image_part()]}]
    async with client_for(responding_transport(400, body)) as client:
        with pytest.raises(UpstreamRejected) as exc:
            async for _ in chat_completion_stream(
                endpoint_row(), model_row(), messages, client=client
            ):
                pass
    assert secret not in exc.value.detail
    assert "bad request" not in exc.value.detail


async def test_detail_dropped_when_body_echoes_the_api_key() -> None:
    """M3: the probe relays the scrubbed line to an admin's browser, and some
    proxies echo the Authorization header in a 401 body — so the stored key
    is a secret the scrubber blanks like message text, on every path that
    builds a detail (listing, completion, stream)."""
    key = "sk-live-SECRETKEY1234"
    body = f'{{"error": "invalid api key: Bearer {key}"}}'
    endpoint = endpoint_row(api_key=key)
    async with client_for(responding_transport(401, body)) as client:
        with pytest.raises(UpstreamRejected) as exc:
            await chat_completion(endpoint, model_row(), MESSAGES, client=client)
        assert key not in exc.value.detail
        assert "invalid api key" not in exc.value.detail  # dropped entirely
        assert exc.value.detail == "Unauthorized"  # the reason phrase stands in

        with pytest.raises(UpstreamRejected) as exc:
            await list_models(endpoint, client=client)
        assert key not in exc.value.detail

        with pytest.raises(UpstreamRejected) as exc:
            async for _ in chat_completion_stream(
                endpoint,
                model_row(),
                MESSAGES,
                client=client,
            ):
                pass
        assert key not in exc.value.detail

    # Control: without a stored key the same body is relayed (truncated).
    async with client_for(responding_transport(401, body)) as client:
        with pytest.raises(UpstreamRejected) as exc:
            await chat_completion(endpoint_row(), model_row(), MESSAGES, client=client)
        assert "invalid api key" in exc.value.detail


# --- M3.5: the level fragment, extra_body, and replayed traces in the estimate ---


def test_est_prompt_tokens_counts_replayed_reasoning() -> None:
    # A replayed trace (rows with resend_reasoning) is prompt text upstream,
    # so the clamp and the fit check must see it; a missing or empty key
    # costs nothing.
    plain = [{"role": "user", "content": "x" * 400}, {"role": "assistant", "content": "y" * 40}]
    assert est_prompt_tokens(plain) == 110
    replayed = [
        plain[0],
        {**plain[1], "reasoning_content": "z" * 800},
        {"role": "user", "content": "q" * 4},
    ]
    assert est_prompt_tokens(replayed) == 110 + 200 + 1
    assert est_prompt_tokens([{**plain[1], "reasoning_content": None}]) == 10
    assert est_prompt_tokens([{**plain[1], "reasoning_content": ""}]) == 10


def test_prompt_size_is_measured_prefix_plus_the_rest_or_the_whole_estimate() -> None:
    # The gate's and the clamp's reckoning. With a measurement it is the
    # engine's count of everything BEFORE the latest reply plus the estimate
    # of that reply and what follows; without one, the whole-payload estimate.
    payload = [
        {"role": "system", "content": "s" * 400},  # 100
        {"role": "user", "content": "u" * 400},  # 100
        {"role": "assistant", "content": "a" * 40, "reasoning_content": "r" * 80},  # 10 + 20
        {"role": "user", "content": "n" * 40},  # 10
    ]
    assert prompt_size(payload, None) == 240
    # The engine counted 5000 for the first two messages (the chars // 4
    # estimate said 200 — template overhead the estimate cannot see): the
    # measured number wins for the prefix, the estimate covers the rest.
    assert prompt_size(payload, 5000) == 5000 + 30 + 10
    # ...but never below the whole-payload estimate: a measurement taken
    # when the prefix went out WITHOUT its traces (replay turned on since)
    # undercounts what the same prefix carries now; the estimate sees them.
    grown = [payload[0], {**payload[1], "reasoning_content": "r" * 8000}, *payload[2:]]  # +2000
    assert prompt_size(grown, 50) == est_prompt_tokens(grown) == 2240
    # No assistant message to anchor on (a measurement with no reply cannot
    # happen, but the helper must not guess): the whole estimate.
    assert prompt_size(payload[:2], 5000) == 200
    assert prompt_size([], None) == 0


async def test_extra_body_merges_last_over_the_fragment(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    from bungalow.reasoning import preset_values, validate_struct

    model = model_row(**validate_struct(preset_values("dial_reasoning_effort")).columns())
    await chat_completion(
        endpoint_row(),
        model,
        MESSAGES,
        client=client,
        reasoning_level="high",
        extra_body={"reasoning_effort": "low", "seed": 42},
    )
    body = fake.last_body()
    assert body["reasoning_effort"] == "low"  # extra_body wins over the level's fragment
    assert body["seed"] == 42
    assert body["max_tokens"] == 4096

    # The same on the streamed paths, and a level of None is a plain request.
    fake.script_stream(["ok"])
    async for _ in chat_completion_stream(
        endpoint_row(),
        model,
        MESSAGES,
        client=client,
        extra_body={"max_tokens": 7},
    ):
        pass
    body = fake.last_body()
    assert body["max_tokens"] == 7 and "reasoning_effort" not in body
    await chat_completion(endpoint_row(), model, MESSAGES, client=client, reasoning_level=None)
    assert "reasoning_effort" not in fake.last_body()


async def test_probe_stream_takes_a_level_and_extra_body(
    fake: FakeOpenAI, client: httpx.AsyncClient
) -> None:
    from bungalow.reasoning import preset_values, validate_struct
    from bungalow.upstream import probe_stream

    model = model_row(**validate_struct(preset_values("switch_enable_thinking")).columns())
    fake.script_stream([{"reasoning_content": "t"}, "ok"])
    result = await probe_stream(
        endpoint_row(),
        model,
        MESSAGES,
        client=client,
        reasoning_level="on",
        output_cap=10,
        include_usage=True,
        extra_body={"temperature": 0},
    )
    body = fake.last_body()
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert body["temperature"] == 0 and body["max_tokens"] == 10
    assert body["stream_options"] == {"include_usage": True}
    assert result["reasoning"] == "t" and result["reasoning_source"] == "field"
    assert result["usage"] is not None


async def test_unknown_level_is_a_programming_error(client: httpx.AsyncClient) -> None:
    # Callers validate against the row's levels first (the send route's 422);
    # the client never maps an unknown id onto another.
    with pytest.raises(ValueError, match="unknown reasoning level"):
        await chat_completion(
            endpoint_row(), model_row(), MESSAGES, client=client, reasoning_level="max"
        )


async def test_the_request_body_goes_out_in_pieces_with_a_content_length(
    fake: FakeOpenAI,
) -> None:
    """M8.10: the body is streamed message by message under an explicit
    Content-Length (an ordinary body on the wire, never chunked transfer),
    decodes to exactly what ``json=`` would have sent, and the messages are
    dropped by the stream once the status is in."""
    fake.script_stream(["ok"])
    messages = [
        {"role": "system", "content": "be brief"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "see"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
            ],
        },
    ]
    async with client_for(fake.transport) as client:
        events = [
            e
            async for e in chat_completion_stream(
                endpoint_row(), model_row(), messages, client=client
            )
        ]
    assert events[-1]["content"] == "ok"
    request = fake.requests[-1]
    assert request.headers["content-type"] == "application/json"
    assert "transfer-encoding" not in request.headers
    assert int(request.headers["content-length"]) == len(request.content)
    body = json.loads(request.content)
    assert body["messages"] == messages
    assert body["model"] == model_row()["model"] and body["stream"] is True
    # The non-streamed path shares the encoder.
    fake.script("fine")
    async with client_for(fake.transport) as client:
        await chat_completion(endpoint_row(), model_row(), messages, client=client)
    request = fake.requests[-1]
    assert int(request.headers["content-length"]) == len(request.content)
    assert json.loads(request.content)["messages"] == messages


def test_the_body_stream_chunks_a_multipart_message_part_by_part() -> None:
    """M8.10: one chunk per part (never a whole multipart message at once),
    the joined chunks are the ``json=`` body byte for byte — non-ASCII text
    included — ``length`` is exactly what goes out, and the messages are
    dropped once the last chunk has been yielded."""
    messages = [
        {"role": "system", "content": "be brief — sois bref"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "café ✓ 日本語"},
                image_part(8),
                {"type": "text", "text": 'a "quoted" line\nand another'},
            ],
            "reasoning_content": "thought — 思考",
        },
        {"role": "assistant", "content": "ok"},
    ]
    body = {"model": "m", "stream": True, "messages": messages}
    stream = _BodyStream(body)
    chunks = list(stream._chunks())
    # head, system, ", ", user head, three parts, "]}", ", ", assistant, close.
    assert len(chunks) == 11
    assert chunks[4:7] == [
        json.dumps(messages[1]["content"][0]).encode(),
        b", " + json.dumps(messages[1]["content"][1]).encode(),
        b", " + json.dumps(messages[1]["content"][2]).encode(),
    ]
    joined = b"".join(chunks)
    assert stream.length == len(joined)
    assert json.loads(joined) == {"model": "m", "stream": True, "messages": messages}
    assert stream.headers(endpoint_row(api_key="k"))["Content-Length"] == str(len(joined))
    assert stream.headers(endpoint_row(api_key="k"))["Authorization"] == "Bearer k"

    async def drain() -> bytes:
        return b"".join([chunk async for chunk in stream])

    assert asyncio.run(drain()) == joined
    assert stream._messages is None  # dropped behind the last chunk


async def test_the_wire_carries_non_ascii_parts_intact(fake: FakeOpenAI) -> None:
    fake.script("fine")
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "café ✓ 日本語"},
                image_part(),
                {"type": "text", "text": "and — more"},
            ],
        }
    ]
    async with client_for(fake.transport) as client:
        await chat_completion(endpoint_row(), model_row(), messages, client=client)
    request = fake.requests[-1]
    assert int(request.headers["content-length"]) == len(request.content)
    assert "transfer-encoding" not in request.headers
    assert json.loads(request.content)["messages"] == messages


async def test_sse_chunks_drop_the_messages_once_the_status_is_in(fake: FakeOpenAI) -> None:
    """The scrub shape is kept only for an error status; on a success it is
    let go before the first frame, not at the stream's end."""
    fake.script_stream(["ok"])
    scrub = [{"content": ["hello"], "reasoning_content": None}]
    url = "http://llm.internal/v1/chat/completions"
    body = {"model": "m", "messages": MESSAGES, "stream": True}
    opened = client_for(fake.transport)
    async with opened as client, client.stream("POST", url, json=body) as response:
        chunks = _SSEChunks(response, scrub, endpoint_row())
        iterator = chunks.__aiter__()
        await iterator.__anext__()
        assert chunks._messages == ()
        async for _ in iterator:
            pass
    # Control: an error status still has the messages to scrub with.
    rejecting = client_for(responding_transport(400, "bad: hello"))
    async with rejecting as client, client.stream("POST", url, json=body) as response:
        chunks = _SSEChunks(response, scrub, endpoint_row())
        with pytest.raises(UpstreamRejected) as exc:
            async for _ in chunks:
                pass
        assert "hello" not in exc.value.detail
        assert chunks._messages == scrub


# --- the scrubber and tool calls ---

ARGUMENT = '{"path": "zq7-notes/zq7-secret.md", "offset": 1}'
TOOL_HISTORY = [
    {"role": "user", "content": "what do my notes say?"},
    {
        "role": "assistant",
        "content": "",
        "reasoning_content": "zq7 the trace I replayed",
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "read_file", "arguments": ARGUMENT},
            }
        ],
    },
    {"role": "tool", "tool_call_id": "c1", "name": "read_file", "content": "zq7 file text inside"},
]
ECHOES = {
    "raw argument": ARGUMENT,
    "single-escaped argument": json.dumps(ARGUMENT)[1:-1],
    "double-escaped argument": json.dumps(json.dumps(ARGUMENT))[1:-1],
    "one leaf": "could not open zq7-notes/zq7-secret.md",
    "tool result": "zq7 file text inside",
    "replayed trace": "zq7 the trace I replayed",
}


async def _detail_on(path: str, body: str) -> str:
    async with client_for(responding_transport(400, body)) as client:
        with pytest.raises(UpstreamRejected) as exc:
            if path == "completion":
                await chat_completion(endpoint_row(), model_row(), TOOL_HISTORY, client=client)
            elif path == "stream":
                async for _ in chat_completion_stream(
                    endpoint_row(), model_row(), TOOL_HISTORY, client=client
                ):
                    pass
            else:
                await probe_stream(endpoint_row(), model_row(), TOOL_HISTORY, client=client)
    return exc.value.detail


@pytest.mark.parametrize("path", ["completion", "stream", "probe"])
@pytest.mark.parametrize("echo", sorted(ECHOES))
async def test_an_echoed_tool_argument_result_or_trace_is_blanked(path: str, echo: str) -> None:
    detail = await _detail_on(path, f'{{"error": "bad request: {ECHOES[echo]}"}}')
    assert "zq7" not in detail
    assert "bad request" not in detail  # dropped entirely
    assert detail == "Bad Request"


@pytest.mark.parametrize("path", ["completion", "stream", "probe"])
async def test_an_unrelated_body_is_still_relayed(path: str) -> None:
    detail = await _detail_on(path, '{"error": "unknown field top_q"}')
    assert detail == '{"error": "unknown field top_q"}'


@pytest.mark.parametrize("path", ["completion", "stream", "probe"])
async def test_deeply_nested_replayed_arguments_still_give_a_rejection(path: str) -> None:
    deep = '{"path": ' + "[" * 2000 + '"zq7 leaf"' + "]" * 2000 + "}"
    history = json.loads(json.dumps(TOOL_HISTORY))
    history[1]["tool_calls"][0]["function"]["arguments"] = deep
    async with client_for(responding_transport(400, '{"error": "bad: zq7 leaf"}')) as client:
        with pytest.raises(UpstreamRejected) as exc:
            if path == "completion":
                await chat_completion(endpoint_row(), model_row(), history, client=client)
            elif path == "stream":
                async for _ in chat_completion_stream(
                    endpoint_row(), model_row(), history, client=client
                ):
                    pass
            else:
                await probe_stream(endpoint_row(), model_row(), history, client=client)
    assert (exc.value.status, exc.value.detail) == (400, "Bad Request")


def test_the_scrub_shape_keeps_the_replayed_arguments_only() -> None:
    shaped = _scrub_shape(
        [
            {
                **TOOL_HISTORY[1],
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": ARGUMENT},
                        "raw_arguments": "never sent",
                    }
                ],
            }
        ]
    )
    assert shaped == [
        {
            "content": [""],
            "reasoning_content": "zq7 the trace I replayed",
            "arguments": [ARGUMENT],
        }
    ]
