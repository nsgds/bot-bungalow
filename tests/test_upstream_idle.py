"""The automatic idle timeout: ``chat_completion_stream(idle_timeout_s=…)``
bounds each gap of that one request, the tighter of it and the client's own
(none when ``upstream_timeout_s`` is 0), with the connect bound kept; without
it a request carries the client's timeout exactly as before (a person's send
has no idle bound by default). MockTransport enforces no timeouts, so this
asserts what a real transport enforces: the timeout on the outgoing request.
A gap that runs out is ``UpstreamTimeout``, the failure the turn maps."""

from pathlib import Path

import pytest
from conftest import make_settings
from fake_openai import FakeOpenAI
from test_upstream import MESSAGES, endpoint_row, model_row

from bungalow.upstream import (
    AUTO_IDLE_TIMEOUT_S,
    CONNECT_TIMEOUT_S,
    UpstreamTimeout,
    chat_completion_stream,
    make_client,
)


async def drain(client, **kwargs) -> list[dict]:
    return [
        event
        async for event in chat_completion_stream(
            endpoint_row(), model_row(), MESSAGES, client=client, **kwargs
        )
    ]


@pytest.mark.parametrize(
    ("configured", "passed", "expected"),
    [
        (0.0, None, None),  # a person's send: no idle bound
        (0.0, AUTO_IDLE_TIMEOUT_S, AUTO_IDLE_TIMEOUT_S),
        (300.0, AUTO_IDLE_TIMEOUT_S, 300.0),  # a tighter admin bound still holds
        (900.0, AUTO_IDLE_TIMEOUT_S, AUTO_IDLE_TIMEOUT_S),
        (900.0, None, 900.0),
    ],
)
async def test_the_idle_bound_rides_that_request_alone(
    configured: float, passed: float | None, expected: float | None
) -> None:
    fake = FakeOpenAI(models=["m-a"])
    settings = make_settings(Path("/tmp/unused"), upstream_timeout_s=configured)
    async with make_client(settings, transport=fake.transport) as client:
        kwargs = {} if passed is None else {"idle_timeout_s": passed}
        events = await drain(client, **kwargs)
        assert events[-1]["type"] == "done"
        timeout = fake.requests[-1].extensions["timeout"]
        assert timeout["read"] == expected
        assert timeout["connect"] == CONNECT_TIMEOUT_S
        # The client's own setting is untouched for the next request.
        await drain(client)
        assert fake.requests[-1].extensions["timeout"]["read"] == (configured or None)


async def test_an_idle_gap_that_runs_out_is_an_upstream_timeout() -> None:
    fake = FakeOpenAI(models=["m-a"])
    fake.script_stream(["one", "two"], timeout_after=1)
    settings = make_settings(Path("/tmp/unused"), upstream_timeout_s=0.0)
    async with make_client(settings, transport=fake.transport) as client:
        with pytest.raises(UpstreamTimeout) as raised:
            await drain(client, idle_timeout_s=AUTO_IDLE_TIMEOUT_S)
        assert raised.value.connect is False


def test_the_automatic_idle_bound_is_ten_minutes() -> None:
    assert AUTO_IDLE_TIMEOUT_S == 600.0
