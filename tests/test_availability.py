"""Availability state-transition suite: the tri-state mapping table on
the availability route AND the picker — every row: disabled, connect
failure, connect timeout, read timeout → null ``probe_timeout``, 504 → null
``upstream_timeout``, 502 → null ``upstream_error``, 503 / 401 / 404 →
false, not listed, listed — disabled winning over listed, recovery through
an inconclusive answer, and the pre-send 409 gate (refusing on false alone).

The exception-contract and fake-endpoint guards stay at the top.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from conftest import app_with, as_admin, as_user, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI

from bungalow import availability as availability_module
from bungalow import upstream
from bungalow.availability import (
    INCONCLUSIVE_REASONS,
    LISTED_NOTHING_TAIL_S,
    classify_listing_failure,
)
from bungalow.db import connect, db_path
from bungalow.streamhub import hub
from bungalow.upstream import (
    UpstreamInterrupted,
    UpstreamRejected,
    UpstreamTimeout,
    UpstreamUnreachable,
)

# The probe timeout the matrix runs under: a listing parked longer than this
# is the read-timeout row, without a 5 s wait.
FAST_PROBE_S = 0.05


async def _exec(app: FastAPI, sql: str, *params: object) -> None:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(sql, params)
        await db.commit()
    finally:
        await db.close()


async def set_enabled(app: FastAPI, enabled: bool, model: str = "test-model") -> None:
    await _exec(
        app, "UPDATE model_settings SET enabled = ? WHERE model = ?", 1 if enabled else 0, model
    )


async def make_conversation(
    client: httpx.AsyncClient,
    uid: str = "alice",
    endpoint_id: str = "ep-1",
    model: str = "test-model",
) -> str:
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": endpoint_id, "model": model},
        headers=as_user(uid),
    )
    assert response.status_code == 201
    return response.json()["id"]


async def availability(client: httpx.AsyncClient, conversation_id: str, uid: str = "alice") -> dict:
    response = await client.get(
        f"/api/conversations/{conversation_id}/availability", headers=as_user(uid)
    )
    assert response.status_code == 200
    return response.json()


async def picker(client: httpx.AsyncClient) -> list[tuple[str, bool | None]]:
    response = await client.get("/api/models", headers=as_user("alice"))
    assert response.status_code == 200  # never an error, whatever the endpoints do
    return [(m["model"], m["live"]) for m in response.json()]


# --- upstream/fake contract guards -------------------------------------------


def test_upstream_rejected_carries_status_and_scrubbed_detail() -> None:
    err = UpstreamRejected(503, "Service Unavailable")
    assert err.status == 503
    assert err.detail == "Service Unavailable"
    assert isinstance(err, Exception)
    assert not isinstance(err, UpstreamUnreachable)


async def test_fake_endpoint_down_raises_connect_error(fake_openai: FakeOpenAI) -> None:
    fake_openai.down = True
    async with httpx.AsyncClient(transport=fake_openai.transport, base_url="http://fake") as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("/v1/models")
        fake_openai.down_exc = httpx.ConnectTimeout
        with pytest.raises(httpx.ConnectTimeout):
            await client.get("/v1/models")


async def test_fake_endpoint_scripted_failure_status(fake_openai: FakeOpenAI) -> None:
    fake_openai.fail_status = 404
    async with httpx.AsyncClient(transport=fake_openai.transport, base_url="http://fake") as client:
        response = await client.post("/v1/chat/completions", json={"messages": []})
        assert response.status_code == 404
        # /v1/models still answers: model-gone and endpoint-down are distinct states.
        listing = await client.get("/v1/models")
        assert listing.status_code == 200
        assert [m["id"] for m in listing.json()["data"]] == ["test-model"]
        # A scripted failure body — the router's shape — rides fail_status.
        fake_openai.fail_status = 503
        fake_openai.fail_body = {"error": {"code": "model_not_running", "message": "not running"}}
        response = await client.post("/v1/chat/completions", json={"messages": []})
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "model_not_running"


async def test_fake_endpoint_scripted_listing_status_and_slow_listing(
    fake_openai: FakeOpenAI,
) -> None:
    """The M4 listing hooks: a status (with a generic or a given body) on
    /v1/models while completions still answer, and a delay that, past the
    request's read timeout, fails as httpx would — after the timeout, not
    after the delay."""
    async with httpx.AsyncClient(transport=fake_openai.transport, base_url="http://fake") as client:
        fake_openai.models_status = 504
        listing = await client.get("/v1/models")
        assert listing.status_code == 504 and "error" in listing.json()
        response = await client.post("/v1/chat/completions", json={"messages": []})
        assert response.status_code == 200
        fake_openai.models_body = {"error": {"code": "upstream_timeout"}}
        assert (await client.get("/v1/models")).json() == fake_openai.models_body
        fake_openai.models_status = None
        listing = await client.get("/v1/models")
        assert listing.status_code == 200 and listing.json() == fake_openai.models_body
        fake_openai.models_body = None

        fake_openai.models_delay_s = 0.5
        started = asyncio.get_running_loop().time()
        with pytest.raises(httpx.ReadTimeout):
            await client.get("/v1/models", timeout=httpx.Timeout(FAST_PROBE_S))
        assert asyncio.get_running_loop().time() - started < 0.4
        assert fake_openai.requests[-1].url.path == "/v1/models"  # it reached the host
        # Under the delay, the listing answers (slowly).
        listing = await client.get("/v1/models", timeout=httpx.Timeout(1.0))
        assert listing.status_code == 200


# --- the mapping table, as a pure function -----------------------------------


def test_classify_listing_failure_table() -> None:
    unreachable = (False, "endpoint_unreachable")
    assert classify_listing_failure(UpstreamUnreachable("refused")) == unreachable
    assert classify_listing_failure(UpstreamTimeout("connect", connect=True)) == unreachable
    assert classify_listing_failure(UpstreamTimeout("read", connect=False)) == (
        None,
        "probe_timeout",
    )
    assert classify_listing_failure(UpstreamRejected(504, "Gateway Timeout")) == (
        None,
        "upstream_timeout",
    )
    assert classify_listing_failure(UpstreamRejected(502, "Bad Gateway")) == (
        None,
        "upstream_error",
    )
    assert classify_listing_failure(UpstreamInterrupted("reset")) == (None, "probe_interrupted")
    for status in (503, 500, 429, 404, 401, 400):
        assert classify_listing_failure(UpstreamRejected(status, "x")) == unreachable, status
    assert INCONCLUSIVE_REASONS == {
        "probe_timeout",
        "probe_interrupted",
        "upstream_timeout",
        "upstream_error",
        "listed_nothing",
    }


# --- the mapping table, end to end -------------------------------------------


@dataclass(frozen=True)
class Scenario:
    arrange: Callable[[FakeOpenAI], None]
    available: bool | None
    reason: str | None


def _down(exc: type[httpx.TransportError]) -> Callable[[FakeOpenAI], None]:
    def arrange(fake: FakeOpenAI) -> None:
        fake.down = True
        fake.down_exc = exc

    return arrange


def _status(status: int) -> Callable[[FakeOpenAI], None]:
    def arrange(fake: FakeOpenAI) -> None:
        fake.models_status = status

    return arrange


def _slow(fake: FakeOpenAI) -> None:
    fake.models_delay_s = 10 * FAST_PROBE_S


def _unlist(fake: FakeOpenAI) -> None:
    fake.models.remove("test-model")


# Every row of the table but "disabled" (a DB state, not a listing outcome —
# its route test is below, and the picker never shows a disabled model).
MATRIX = [
    pytest.param(Scenario(lambda fake: None, True, None), id="listed"),
    pytest.param(Scenario(_unlist, False, "model_not_listed"), id="not_listed"),
    pytest.param(
        Scenario(_down(httpx.ConnectError), False, "endpoint_unreachable"), id="connect_error"
    ),
    pytest.param(
        Scenario(_down(httpx.ConnectTimeout), False, "endpoint_unreachable"),
        id="connect_timeout",
    ),
    pytest.param(Scenario(_slow, None, "probe_timeout"), id="read_timeout"),
    pytest.param(
        Scenario(_down(httpx.ReadError), None, "probe_interrupted"), id="read_reset"
    ),
    pytest.param(
        Scenario(_down(httpx.RemoteProtocolError), None, "probe_interrupted"),
        id="protocol_error",
    ),
    pytest.param(Scenario(_status(504), None, "upstream_timeout"), id="http_504"),
    pytest.param(Scenario(_status(502), None, "upstream_error"), id="http_502"),
    pytest.param(Scenario(_status(503), False, "endpoint_unreachable"), id="http_503"),
    pytest.param(Scenario(_status(401), False, "endpoint_unreachable"), id="http_401"),
    pytest.param(Scenario(_status(404), False, "endpoint_unreachable"), id="http_404"),
]


@pytest.fixture
def fast_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upstream, "PROBE_TIMEOUT_S", FAST_PROBE_S)


@pytest.mark.parametrize("scenario", MATRIX)
async def test_availability_route_maps_every_listing_outcome(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    fast_probe: None,
    scenario: Scenario,
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    scenario.arrange(fake_openai)
    started = asyncio.get_running_loop().time()
    assert await availability(client, conversation_id) == {
        "available": scenario.available,
        "reason": scenario.reason,
    }
    assert asyncio.get_running_loop().time() - started < 0.4  # the probe bound holds
    if scenario.reason in INCONCLUSIVE_REASONS:
        assert scenario.available is None  # inconclusive is never false


@pytest.mark.parametrize("scenario", MATRIX)
async def test_picker_live_maps_every_listing_outcome(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    fast_probe: None,
    scenario: Scenario,
) -> None:
    await seed_model(app)
    await seed_model(app, model="second")
    fake_openai.models.append("second")
    scenario.arrange(fake_openai)
    live = scenario.available if scenario.available is not True else True
    listing_answered = scenario.reason in (None, "model_not_listed")
    expected = [("second", True if listing_answered else live), ("test-model", live)]
    assert await picker(client) == expected
    # One probe per endpoint, not per model.
    assert sum(1 for r in fake_openai.requests if r.url.path.endswith("/v1/models")) == 1


async def test_reason_model_disabled(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    await set_enabled(app, False)
    assert await availability(client, conversation_id) == {
        "available": False,
        "reason": "model_disabled",
    }


async def test_deleted_settings_row_reads_as_disabled(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    await _exec(app, "DELETE FROM model_settings WHERE model = ?", "test-model")
    assert await availability(client, conversation_id) == {
        "available": False,
        "reason": "model_disabled",
    }


async def test_disabled_wins_over_listing_and_skips_the_probe(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    await set_enabled(app, False)
    fake_openai.down = True

    probes_before = len(fake_openai.requests)
    assert (await availability(client, conversation_id))["reason"] == "model_disabled"
    assert len(fake_openai.requests) == probes_before


async def test_null_covers_the_inconclusive_endpoint_only(
    tmp_path: Path, fake_openai: FakeOpenAI
) -> None:
    """An inconclusive listing nulls every model of THAT endpoint and no
    other: the fake keys the 504 on the host, so two endpoints on one
    transport diverge."""

    class Split(FakeOpenAI):
        def _handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.host == "busy" and request.url.path.endswith("/v1/models"):
                self.requests.append(request)
                return httpx.Response(504, json={"error": {"code": "upstream_timeout"}})
            return super()._handle(request)

    fake = Split(models=["test-model", "a", "b"])
    async with app_with(tmp_path, fake) as (app, client):
        await seed_model(app)
        await seed_model(app, endpoint_id="ep-busy", model="a", base_url="http://busy")
        await seed_model(app, endpoint_id="ep-busy", model="b", base_url="http://busy")
        assert await picker(client) == [("test-model", True), ("a", None), ("b", None)]
        busy = await make_conversation(client, endpoint_id="ep-busy", model="a")
        healthy = await make_conversation(client)
        assert await availability(client, busy) == {"available": None, "reason": "upstream_timeout"}
        assert await availability(client, healthy) == {"available": True, "reason": None}


# --- recovery ----------------------------------------------------------------


async def test_recovery_transitions(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)

    fake_openai.down = True
    assert (await availability(client, conversation_id))["reason"] == "endpoint_unreachable"
    fake_openai.down = False
    assert (await availability(client, conversation_id))["available"] is True

    fake_openai.models.remove("test-model")
    assert (await availability(client, conversation_id))["reason"] == "model_not_listed"
    fake_openai.models.append("test-model")
    assert (await availability(client, conversation_id))["available"] is True

    await set_enabled(app, False)
    assert (await availability(client, conversation_id))["reason"] == "model_disabled"
    await set_enabled(app, True)
    assert (await availability(client, conversation_id))["available"] is True

    # Through an inconclusive stretch: null, then whatever the next probe settles.
    fake_openai.models_status = 502
    assert await availability(client, conversation_id) == {
        "available": None,
        "reason": "upstream_error",
    }
    fake_openai.models_status = 503
    assert (await availability(client, conversation_id))["available"] is False
    fake_openai.models_status = None
    assert (await availability(client, conversation_id))["available"] is True


# --- the picker (/api/models) ------------------------------------------------


async def test_picker_lists_enabled_models_only(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    await _exec(
        app,
        "INSERT INTO model_settings (id, endpoint_id, model, enabled, context_length)"
        " VALUES (?, 'ep-1', 'hidden-model', 0, 8192)",
        uuid4().hex,
    )
    response = await client.get("/api/models", headers=as_user("alice"))
    assert response.status_code == 200
    assert response.json() == [
        {
            "endpoint_id": "ep-1",
            "endpoint_name": "Test endpoint",
            "model": "test-model",
            "display_name": "test-model",  # falls back to the model id
            "vision": False,
            "tools": False,
            "tool_pictures": False,
            "tool_writes": False,
            "picture_tokens": 1024,  # unmeasured: the fixed estimate
            "live": True,
            # A bare row is the Always-on preset (no composer control).
            "reasoning": {"shape": "none", "levels": ["on"], "default": "on"},
        }
    ]


async def test_picker_display_name_vision_and_tools_come_from_settings(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app)
    await _exec(
        app,
        "UPDATE model_settings SET display_name = 'Friendly', vision = 1, tools = 1,"
        " tool_pictures = 1, picture_tokens = 3700 WHERE model = ?",
        "test-model",
    )
    response = await client.get("/api/models", headers=as_user("alice"))
    entry = response.json()[0]
    assert entry["display_name"] == "Friendly"
    assert entry["vision"] is True
    assert entry["tools"] is True
    assert entry["tool_pictures"] is True
    assert entry["picture_tokens"] == 3700
    # A measured figure under the estimate still counts as the estimate.
    await _exec(app, "UPDATE model_settings SET picture_tokens = 270 WHERE model = ?", "test-model")
    entry = (await client.get("/api/models", headers=as_user("alice"))).json()[0]
    assert entry["picture_tokens"] == 1024
    # Tool pictures as offered: never without vision (or tools).
    for off in ("vision", "tools"):
        await _exec(app, f"UPDATE model_settings SET {off} = 0 WHERE model = ?", "test-model")
        entry = (await client.get("/api/models", headers=as_user("alice"))).json()[0]
        assert entry["tool_pictures"] is False
        await _exec(app, f"UPDATE model_settings SET {off} = 1 WHERE model = ?", "test-model")
    # Writes as offered: tools on an endpoint that reports usage.
    entry = (await client.get("/api/models", headers=as_user("alice"))).json()[0]
    assert entry["tool_writes"] is True
    await _exec(app, "UPDATE endpoints SET send_include_usage = 0")
    entry = (await client.get("/api/models", headers=as_user("alice"))).json()[0]
    assert (entry["tools"], entry["tool_writes"]) == (True, False)
    await _exec(app, "UPDATE endpoints SET send_include_usage = 1")
    await _exec(app, "UPDATE model_settings SET tools = 0")
    entry = (await client.get("/api/models", headers=as_user("alice"))).json()[0]
    assert entry["tool_writes"] is False


async def test_unparseable_base_url_row_degrades_not_500(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """A stored endpoint row with a base_url httpx cannot parse (predating the
    write-time validator) must degrade exactly like a down endpoint — one bad
    row must never 500 the whole picker or the admin merge."""
    await seed_model(app)
    await seed_model(app, endpoint_id="ep-bad", model="bad-model", base_url="http://[::1")

    assert set(await picker(client)) == {("test-model", True), ("bad-model", False)}

    response = await client.get("/api/admin/endpoints/ep-bad", headers=as_admin())
    assert response.status_code == 200
    assert response.json()["reachable"] is False


# --- the pre-send gate -------------------------------------------------------


async def test_send_is_409_when_disabled(app: FastAPI, client: httpx.AsyncClient) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    await set_enabled(app, False)

    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "hello?"},
        headers=as_user("alice"),
    )
    assert response.status_code == 409
    assert response.json()["detail"]["reason"] == "model_disabled"

    await set_enabled(app, True)
    response = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    assert response.json()["messages"] == []  # nothing persisted by the refusal


async def test_send_is_409_when_endpoint_down_then_recovers(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    fake_openai.down = True

    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "hello?"},
        headers=as_user("alice"),
    )
    assert response.status_code == 409
    assert response.json()["detail"]["reason"] == "endpoint_unreachable"

    fake_openai.down = False
    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "hello?"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201


async def test_send_refuses_on_false_alone_and_proceeds_when_inconclusive(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """M4: the gate refuses a DEFINITIVE unavailability (503 here) and lets
    an INCONCLUSIVE probe (504) through — the send itself is the better
    probe, and the completion route is up."""
    await seed_model(app)
    conversation_id = await make_conversation(client)

    fake_openai.models_status = 503
    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "hello?"},
        headers=as_user("alice"),
    )
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "error": "model_unavailable",
        "reason": "endpoint_unreachable",
    }
    assert fake_openai.completion_bodies() == []

    fake_openai.models_status = 504
    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "hello?"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201, response.text
    assert response.json()["assistant_message"]["content"] == "ok"
    assert len(fake_openai.completion_bodies()) == 1


# --- M14: an empty listing while Bungalow's own request runs ------------------
#
# Some servers list NOTHING while busy with a prefill. An empty listing is
# inconclusive only while Bungalow itself has a request open on the endpoint
# (a hub generation of anyone's, a wizard run, a context probe) or ended one
# within LISTED_NOTHING_TAIL_S; otherwise it stays definitive.


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(availability_module.activity, "_clock", fake)
    return fake


async def _hold_generation(uid: str = "bob", endpoint_id: str = "ep-1") -> asyncio.Event:
    """Register a generation on the endpoint in the hub, for another person's
    conversation, until the returned event is set."""
    release = asyncio.Event()

    async def run(_generation: object) -> None:
        await release.wait()

    hub.start(f"held-{uuid4().hex}", run, uid=uid, endpoint_id=endpoint_id)
    await asyncio.sleep(0)
    return release


async def _settle(release: asyncio.Event) -> None:
    release.set()
    for _ in range(20):
        if not any(g.conversation_id.startswith("held-") for g in hub.generations()):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("held generation did not end")


async def test_empty_listing_with_nothing_in_flight_is_definitive(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    fake_openai.models.clear()
    assert await availability(client, conversation_id) == {
        "available": False,
        "reason": "model_not_listed",
    }
    assert await picker(client) == [("test-model", False)]


async def test_empty_listing_while_another_persons_generation_runs_is_inconclusive(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """Process-wide: bob's generation on the endpoint proves it running for
    alice's picker and availability."""
    await seed_model(app)
    conversation_id = await make_conversation(client)
    fake_openai.models.clear()
    release = await _hold_generation(uid="bob")
    try:
        assert await availability(client, conversation_id) == {
            "available": None,
            "reason": "listed_nothing",
        }
        assert await picker(client) == [("test-model", None)]
    finally:
        await _settle(release)


async def test_generation_on_another_endpoint_proves_nothing(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    fake_openai.models.clear()
    release = await _hold_generation(endpoint_id="ep-other")
    try:
        assert (await availability(client, conversation_id))["available"] is False
    finally:
        await _settle(release)


async def test_empty_listing_during_a_wizard_or_probe_run_is_inconclusive(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    fake_openai.models.clear()
    assert (await availability(client, conversation_id))["available"] is False
    for key in (("ep-1", "test-model"), ("ep-1", "test-model", "measure-context")):
        app.state.wizard_progress[key] = {}
        try:
            assert await availability(client, conversation_id) == {
                "available": None,
                "reason": "listed_nothing",
            }, key
        finally:
            del app.state.wizard_progress[key]


async def test_tail_after_the_last_request_then_definitive(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, clock: _Clock
) -> None:
    """A stopped prefill keeps the engine busy a few seconds: an empty
    listing stays inconclusive for the tail after Bungalow's request ends,
    and is definitive past it — a really stopped endpoint still hides."""
    await seed_model(app)
    conversation_id = await make_conversation(client)
    fake_openai.models.clear()
    release = await _hold_generation()
    await _settle(release)
    clock.now += LISTED_NOTHING_TAIL_S - 1
    assert (await availability(client, conversation_id))["reason"] == "listed_nothing"
    clock.now += 2
    assert await availability(client, conversation_id) == {
        "available": False,
        "reason": "model_not_listed",
    }


async def test_a_non_empty_listing_does_not_end_the_tail(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, clock: _Clock
) -> None:
    """A busy server's empty listings are intermittent: empty, full, empty
    inside the tail stays inconclusive."""
    await seed_model(app)
    conversation_id = await make_conversation(client)
    release = await _hold_generation()
    await _settle(release)
    fake_openai.models.clear()
    assert (await availability(client, conversation_id))["reason"] == "listed_nothing"
    fake_openai.models[:] = ["test-model"]
    assert (await availability(client, conversation_id))["available"] is True
    fake_openai.models.clear()
    clock.now += 5
    assert (await availability(client, conversation_id))["reason"] == "listed_nothing"


async def test_wizard_and_probe_ends_start_the_tail(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI, clock: _Clock
) -> None:
    await seed_model(app)
    conversation_id = await make_conversation(client)
    fake_openai.models.clear()
    availability_module.activity.ended("ep-1")
    assert (await availability(client, conversation_id))["reason"] == "listed_nothing"


async def test_send_proceeds_on_an_empty_listing_while_another_generation_runs(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """The reported bug: a second chat's send while the endpoint lists
    nothing mid-prefill goes out instead of 409. Control: the same empty
    listing with nothing in flight refuses."""
    await seed_model(app)
    conversation_id = await make_conversation(client)
    fake_openai.models.clear()
    response = await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "hello?"},
        headers=as_user("alice"),
    )
    assert response.status_code == 409
    release = await _hold_generation(uid="bob")
    try:
        response = await client.post(
            f"/api/conversations/{conversation_id}/messages",
            json={"content": "hello?"},
            headers=as_user("alice"),
        )
        assert response.status_code == 201, response.text
    finally:
        await _settle(release)


async def test_admin_discovery_reports_the_raw_listing(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    """The admin endpoint page is not judged: an empty listing there reads
    as not listed even while a generation runs."""
    await seed_model(app)
    fake_openai.models.clear()
    release = await _hold_generation()
    try:
        response = await client.get("/api/admin/endpoints/ep-1", headers=as_admin())
        assert response.status_code == 200
        assert response.json()["reachable"] is True
        statuses = {m["model"]: m["status"] for m in response.json()["models"]}
        assert statuses["test-model"] == "not_listed"
    finally:
        await _settle(release)


async def test_silent_endpoints_are_waited_for_together_and_one_that_raises_costs_only_itself(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bungalow.routes import models as models_routes

    await seed_model(app)
    for number in range(2, 6):
        await seed_model(
            app, endpoint_id=f"ep-{number}", model="m", base_url=f"http://host{number}/v1"
        )
    waiting = 0
    together = asyncio.Event()

    async def listing(endpoint: dict[str, str], *, client: httpx.AsyncClient) -> list[str]:
        nonlocal waiting
        waiting += 1
        if waiting == 5:
            together.set()
        await asyncio.wait_for(together.wait(), 5)  # one after another never gets here
        if "host3" in endpoint["base_url"]:
            raise UnicodeEncodeError("ascii", "\u2026", 0, 1, "a pasted key")
        return ["m", "test-model"]

    monkeypatch.setattr(availability_module.upstream, "list_models", listing)
    assert models_routes.probe_listing is availability_module.probe_listing
    response = await client.get("/api/models", headers=as_user("alice"))
    assert response.status_code == 200, response.text
    live = {row["endpoint_id"]: row["live"] for row in response.json()}
    assert live == {"ep-1": True, "ep-2": True, "ep-3": False, "ep-4": True, "ep-5": True}


@pytest.mark.parametrize("key", ["sk-abc\u2026", "\u201csk\u201d", "sk\nabc", "sk\x7f"])
async def test_a_key_no_header_carries_is_refused_and_a_stored_one_named(
    app: FastAPI, client: httpx.AsyncClient, key: str
) -> None:
    body = {"name": "E", "base_url": "http://fake", "api_key": key}
    refused = await client.post("/api/admin/endpoints", json=body, headers=as_admin())
    assert refused.status_code == 422
    assert "plain characters only" in refused.text
    assert "input" not in refused.json()["detail"][0]  # the key isn't sent back
    trimmed = body | {"api_key": "  sk-abc\n"}
    made = await client.post("/api/admin/endpoints", json=trimmed, headers=as_admin())
    assert made.status_code == 201, made.text
    detail = f"/api/admin/endpoints/{made.json()['id']}"
    assert (await client.get(detail, headers=as_admin())).json()["key_unusable"] is False
    # One stored by an earlier version: that endpoint alone is out.
    await seed_model(app, api_key=key)
    shown = (await client.get("/api/admin/endpoints/ep-1", headers=as_admin())).json()
    assert (shown["reachable"], shown["key_unusable"]) == (False, True)
    models = await client.get("/api/models", headers=as_user("alice"))
    assert [row["live"] for row in models.json()] == [False]
