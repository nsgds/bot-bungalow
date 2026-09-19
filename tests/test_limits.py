"""M8.7: the upload caps as admin settings. ``GET``/``PUT /api/admin/settings``
— the env defaults without a row, an override and its ``source``, a null
clearing it, the bounds (422), an unknown key (422), non-admin 403 — and
that the upload route reads the caps per request: a lowered byte cap
refuses the next upload and a lowered page cap the next PDF, no restart.
M8.8: the ceilings follow the container's memory, a saved value above the
ceiling is clamped in force (the row kept), a PUT above it is 422, the
report carries the memory figure, and the upload route honours the clamp."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest
from conftest import UPLOAD_HEADERS, as_admin, as_user, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from pdf_fixtures import simple_pdf

from bungalow import limits, memory

GIB = 1024**3


def container(monkeypatch: pytest.MonkeyPatch, gib: float) -> None:
    monkeypatch.setattr(memory, "limit_bytes", lambda: (int(gib * GIB), "cgroup"))


JSON = {"Content-Type": "application/json"}
VISION = {"endpoint_id": "ep-1", "model": "test-model"}


async def get_limits(client: httpx.AsyncClient) -> dict[str, Any]:
    response = await client.get("/api/admin/settings", headers=as_admin())
    assert response.status_code == 200, response.text
    return response.json()


async def put_limits(client: httpx.AsyncClient, body: dict[str, Any]) -> httpx.Response:
    return await client.put("/api/admin/settings", json=body, headers=as_admin())


async def upload(
    client: httpx.AsyncClient, data: bytes, filename: str, content_type: str
) -> httpx.Response:
    return await client.post(
        "/api/attachments",
        files={"file": (filename, data, content_type)},
        data=VISION,
        headers=as_user("alice") | UPLOAD_HEADERS,
    )


async def test_defaults_come_from_the_environment_until_an_admin_overrides(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    container(monkeypatch, 2)
    settings = app.state.settings
    mb, pages = settings.max_upload_mb, settings.pdf_max_pages
    report = await get_limits(client)
    assert report == {
        "limits": {
            "max_upload_mb": {
                "value": mb, "saved": None, "default": mb, "floor": 1, "ceiling": 128,
                "source": "env", "clamped": False,
            },
            "pdf_max_pages": {
                "value": pages, "saved": None, "default": pages, "floor": 4, "ceiling": 32,
                "source": "env", "clamped": False,
            },
        },
        "memory": {
            "limit_bytes": 2 * GIB,
            "source": "cgroup",
            # 2048 MiB less idle 100, two decodes 800, two renders 320 and
            # four 2× reads at the 20 MB default: 668 MiB for sends.
            "send_budget_bytes": 668 * 1024**2,
            "max_image_bytes": 668 * 1024**2 // limits.WEIGHT_FACTOR,
        },
    }
    response = await put_limits(client, {"pdf_max_pages": 5})
    assert response.status_code == 200, response.text
    assert response.json()["limits"]["pdf_max_pages"] == {
        "value": 5, "saved": 5, "default": pages, "floor": 4, "ceiling": 32,
        "source": "admin", "clamped": False,
    }
    assert response.json()["limits"]["max_upload_mb"]["source"] == "env"  # untouched
    # A second PUT naming one key leaves the other override alone.
    assert (await put_limits(client, {"max_upload_mb": 5})).status_code == 200
    current = (await get_limits(client))["limits"]
    assert (current["max_upload_mb"]["value"], current["pdf_max_pages"]["value"]) == (5, 5)
    # null clears: back to the env default, source env.
    response = await put_limits(client, {"pdf_max_pages": None})
    assert response.json()["limits"]["pdf_max_pages"]["source"] == "env"
    assert response.json()["limits"]["pdf_max_pages"]["value"] == pages
    assert response.json()["limits"]["max_upload_mb"]["value"] == 5


async def test_a_downsized_container_clamps_the_value_in_force_and_keeps_the_row(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    container(monkeypatch, 2)
    saved = await put_limits(client, {"max_upload_mb": 100, "pdf_max_pages": 30})
    assert saved.status_code == 200
    container(monkeypatch, 1)  # 64 MB, 16 pages
    report = await get_limits(client)
    assert report["memory"]["limit_bytes"] == GIB
    assert report["limits"]["max_upload_mb"] == {
        "value": 64, "saved": 100, "default": app.state.settings.max_upload_mb,
        "floor": 1, "ceiling": 64, "source": "admin", "clamped": True,
    }
    assert report["limits"]["pdf_max_pages"]["value"] == 16
    assert report["limits"]["pdf_max_pages"]["clamped"] is True
    # A PUT above the ceiling is refused, naming it; at the ceiling it lands.
    response = await put_limits(client, {"max_upload_mb": 100})
    assert response.status_code == 422
    assert "at most 64" in response.text
    assert (await put_limits(client, {"max_upload_mb": 64})).status_code == 200
    # Back up: the untouched page row is restored in full.
    container(monkeypatch, 4)
    report = await get_limits(client)
    assert report["limits"]["pdf_max_pages"] == {
        "value": 30, "saved": 30, "default": app.state.settings.pdf_max_pages,
        "floor": 4, "ceiling": 64, "source": "admin", "clamped": False,
    }
    # An env default above the ceiling is clamped the same way.
    container(monkeypatch, 0.25)  # 16 MB, 4 pages
    assert (await put_limits(client, {"max_upload_mb": None})).status_code == 200
    mb = (await get_limits(client))["limits"]["max_upload_mb"]
    assert (mb["value"], mb["source"], mb["clamped"]) == (16, "env", True)


async def test_a_clamp_is_logged_once_and_in_force_reports_the_clamped_values(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from bungalow.db import connect, db_path

    monkeypatch.setattr(limits, "_clamp_logged", set())  # module state: start clean
    container(monkeypatch, 2)
    assert (await put_limits(client, {"max_upload_mb": 100})).status_code == 200
    container(monkeypatch, 1)
    with caplog.at_level("WARNING", logger="bungalow"):
        await get_limits(client)
        await get_limits(client)
        db = await connect(db_path(app.state.settings.data_dir))
        try:
            assert await limits.in_force(db, app.state.settings) == {
                "max_upload_mb": 64,
                "pdf_max_pages": 16,  # the env default 20, clamped too
            }
        finally:
            await db.close()
    clamp_lines = [r for r in caplog.records if "clamped to 64" in r.getMessage()]
    assert len(clamp_lines) == 1  # three reads, one line


async def test_a_small_container_is_warned_about_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    fake_openai: FakeOpenAI,
) -> None:
    from conftest import make_settings

    from bungalow.main import create_app

    monkeypatch.setattr(limits, "_upload_mb_in_force", None)
    monkeypatch.setattr(memory, "limit_bytes", lambda: (512 * 1024 * 1024, "cgroup"))
    application = create_app(make_settings(tmp_path / "data"), transport=fake_openai.transport)
    with caplog.at_level("WARNING", logger="bungalow"):
        async with application.router.lifespan_context(application):
            pass
    warnings = [m for r in caplog.records if (m := r.getMessage()).startswith("memory limit")]
    # M8.10: the numbers — the floored budget, the envelope at the 20 MB default.
    assert warnings == [
        (
            "memory limit 512 MiB (cgroup) leaves sends 64 MiB after the ~1380 MiB the image"
            " decodes, PDF renders and 20 MB upload reads can need at once; expect kills"
            " under load — 2 GiB is the minimum"
        )
    ]
    caplog.clear()
    monkeypatch.setattr(limits, "_upload_mb_in_force", None)
    monkeypatch.setattr(memory, "limit_bytes", lambda: (2 * GIB, "cgroup"))
    application = create_app(make_settings(tmp_path / "data2"), transport=fake_openai.transport)
    with caplog.at_level("INFO", logger="bungalow"):
        async with application.router.lifespan_context(application):
            pass
    assert not any("minimum" in r.getMessage() for r in caplog.records)
    budget_line = "memory limit 2048 MiB (cgroup): send budget 668 MiB at a 20 MB upload cap"
    assert any(r.getMessage() == budget_line for r in caplog.records)
    # Startup primed the cap the send gate reckons with: no database read per send.
    assert limits._upload_mb_in_force == 20


def test_the_upload_read_gate_is_app_wide_and_bounded() -> None:
    from bungalow.routes import attachments as routes

    class App:
        class state:
            pass

    class Req:
        app = App()

    gate = routes._upload_gate(Req())  # type: ignore[arg-type]
    assert gate is routes._upload_gate(Req())  # type: ignore[arg-type]
    assert gate._value == routes.UPLOAD_CONCURRENCY == 4


async def test_the_upload_route_honours_the_clamped_value(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app, vision=True, context_length=131072, max_output_tokens=4096)
    container(monkeypatch, 2)
    assert (await put_limits(client, {"pdf_max_pages": 30})).status_code == 200
    assert (await upload(client, simple_pdf(20), "r.pdf", "application/pdf")).status_code == 201
    container(monkeypatch, 1)  # ceiling 16 pages: the saved 30 no longer applies
    response = await upload(client, simple_pdf(20), "r.pdf", "application/pdf")
    assert response.status_code == 413
    assert "more than 16 pages" in response.json()["detail"]


async def test_bounds_unknown_keys_and_non_admins(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    for body in (
        {"max_upload_mb": 0},
        {"max_upload_mb": 501},
        {"pdf_max_pages": 3},
        {"pdf_max_pages": 201},
        {"max_upload_mb": "20"},
        {"max_image_dim": 1024},  # not a runtime knob
        {"max_upload_mb": 5, "extra": 1},
    ):
        response = await put_limits(client, body)
        assert response.status_code == 422, body
    container(monkeypatch, 64)  # every hard cap within reach
    for key, (_, low, high) in limits.BOUNDS.items():
        assert (await put_limits(client, {key: low})).status_code == 200
        assert (await put_limits(client, {key: high})).status_code == 200
    assert (await client.get("/api/admin/settings", headers=as_user("bob"))).status_code == 403
    response = await client.put(
        "/api/admin/settings", json={"pdf_max_pages": 2}, headers=as_user("bob")
    )
    assert response.status_code == 403
    assert (await client.get("/api/admin/settings")).status_code == 401


async def test_a_stored_value_outside_its_bounds_is_ignored(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """A row written by hand (or by an older bound) never takes effect."""
    from bungalow.db import connect, db_path

    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(
            "INSERT INTO app_settings (key, value, updated_at) VALUES"
            " ('max_upload_mb', '9999', 't'), ('pdf_max_pages', 'lots', 't')"
        )
        await db.commit()
    finally:
        await db.close()
    current = (await get_limits(client))["limits"]
    assert current["max_upload_mb"]["source"] == "env"
    assert current["pdf_max_pages"]["source"] == "env"


async def test_the_caps_apply_to_the_next_upload_without_a_restart(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app, vision=True, context_length=131072, max_output_tokens=4096)
    container(monkeypatch, 2)
    first = await upload(client, simple_pdf(5), "r.pdf", "application/pdf")
    assert first.status_code == 201, first.text
    assert (await put_limits(client, {"pdf_max_pages": 4})).status_code == 200  # the floor
    response = await upload(client, simple_pdf(5), "r.pdf", "application/pdf")
    assert response.status_code == 413
    assert "more than 4 pages" in response.json()["detail"]
    assert (await upload(client, simple_pdf(4), "r.pdf", "application/pdf")).status_code == 201
    # The byte cap, lowered to 1 MB: a body past it is refused on the next
    # upload — read per request, no restart — and admitted again once cleared.
    assert (await put_limits(client, {"max_upload_mb": 1})).status_code == 200
    padded = simple_pdf(1) + b"\n%" + b"x" * (1024 * 1024 + 10)  # a PDF past 1 MB, still a PDF
    response = await upload(client, padded, "big.pdf", "application/pdf")
    assert response.status_code == 413, response.text
    assert "1 MB" in response.json()["detail"]
    assert (await put_limits(client, {"max_upload_mb": None})).status_code == 200
    assert (await upload(client, padded, "big.pdf", "application/pdf")).status_code == 201


def test_the_send_budget_is_the_container_less_the_envelope() -> None:
    mib = 1024**2
    assert limits.fixed_envelope(20) == (100 + 800 + 320 + 4 * 2 * 20) * mib
    assert limits.send_budget(4 * GIB, 20) == 2716 * mib
    assert limits.send_budget(4 * GIB, 256) == (4096 - 1220 - 2048) * mib
    # The floor says "the envelope does not fit" rather than going negative.
    assert limits.send_budget(GIB, 20) == limits.SEND_BUDGET_FLOOR_BYTES
    assert not limits.envelope_fits(GIB, 20)
    assert limits.envelope_fits(2 * GIB, 20)
    assert not limits.envelope_fits(2 * GIB, 128)  # the 2 GiB ceiling cap starves sends


async def test_a_read_that_began_before_a_write_cannot_put_the_old_cap_back(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M8.10: `effective` refreshes the cap cache only when no write landed
    during its read, so a concurrent upload's read cannot put a pre-PUT
    value back one await after the PUT's own refresh."""
    from bungalow.db import connect, db_path

    container(monkeypatch, 4)
    settings = app.state.settings
    db = await connect(db_path(settings.data_dir))
    try:
        await limits.effective(db, settings)
        assert limits._upload_mb_in_force == settings.max_upload_mb
        real_stored = limits.stored
        real_effective = limits.effective

        async def stored_with_a_put_landing_mid_read(conn: Any) -> dict[str, int]:
            result = await real_stored(conn)  # the old value is in hand...
            monkeypatch.setattr(limits, "stored", real_stored)
            await limits.write(db, {"max_upload_mb": 100})  # ...then the PUT lands
            await real_effective(db, settings)  # and refreshes the cache itself
            assert limits._upload_mb_in_force == 100
            return result

        monkeypatch.setattr(limits, "stored", stored_with_a_put_landing_mid_read)
        report = await limits.effective(db, settings)
        assert report["limits"]["max_upload_mb"]["value"] == settings.max_upload_mb  # what it read
        assert limits._upload_mb_in_force == 100  # but the fresher cache stands
    finally:
        await db.close()


def test_one_upload_read_per_user_at_a_time() -> None:
    """M8.11: a per-user slot in front of the app-wide read gate, so one
    user holds at most one of its four slots."""
    from bungalow.routes import attachments as routes

    class App:
        class state:
            upload_slots: ClassVar[dict[str, asyncio.Semaphore]] = {}

    class Req:
        app = App()

    slot = routes._upload_slot(Req(), "alice")  # type: ignore[arg-type]
    assert slot is routes._upload_slot(Req(), "alice")  # type: ignore[arg-type]
    assert slot is not routes._upload_slot(Req(), "bob")  # type: ignore[arg-type]
    assert slot._value == 1


async def test_a_stalled_upload_body_is_dropped_with_a_408(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M8.11: no data for UPLOAD_IDLE_TIMEOUT_S ends the read with a 408 and
    frees the slot; a slow-but-steady body still lands (the control)."""
    from bungalow.routes import attachments as routes

    await seed_model(app)
    monkeypatch.setattr(routes, "UPLOAD_IDLE_TIMEOUT_S", 0.2)
    boundary = "b0undary"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="endpoint_id"\r\n\r\nep-1\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\ntest-model\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n'
        f"Content-Type: text/plain\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    headers = (
        as_user("alice")
        | UPLOAD_HEADERS
        | {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    )

    async def body(pause: float) -> AsyncIterator[bytes]:
        yield head
        for _ in range(3):
            await asyncio.sleep(pause)
            yield b"hello "
        yield tail

    stalled = await client.post("/api/attachments", content=body(0.5), headers=headers)
    assert stalled.status_code == 408, stalled.text
    assert "stalled" in stalled.json()["detail"]
    steady = await client.post("/api/attachments", content=body(0.05), headers=headers)
    assert steady.status_code == 201, steady.text
    assert steady.json()["size"] == len(b"hello " * 3)


async def test_a_users_second_upload_waits_for_the_first_and_holds_no_app_wide_slot(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """M8.11: the route takes the per-user slot BEFORE the app-wide gate, so
    a user's second body is not read until the first is done and occupies
    none of the four read slots while it waits; another user's upload goes
    straight through meanwhile (the control)."""
    from bungalow.routes import attachments as routes

    await seed_model(app)
    boundary = "b0undary"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="endpoint_id"\r\n\r\nep-1\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\ntest-model\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n'
        f"Content-Type: text/plain\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    content_type = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    release = asyncio.Event()

    async def held() -> AsyncIterator[bytes]:
        yield head
        await release.wait()
        yield b"hello " + tail

    async def whole() -> AsyncIterator[bytes]:
        yield head + b"hello " + tail

    def post(uid: str, body: AsyncIterator[bytes]) -> asyncio.Task[httpx.Response]:
        return asyncio.create_task(
            client.post(
                "/api/attachments",
                content=body,
                headers=as_user(uid) | UPLOAD_HEADERS | content_type,
            )
        )

    first = post("alice", held())
    try:
        for _ in range(200):  # until alice's first read holds its slot and a gate slot
            await asyncio.sleep(0.01)
            gate = getattr(app.state, "upload_gate", None)
            if gate is not None and gate._value == routes.UPLOAD_CONCURRENCY - 1:
                break
        assert app.state.upload_gate._value == routes.UPLOAD_CONCURRENCY - 1
        second = post("alice", whole())
        bob = await post("bob", whole())
        assert bob.status_code == 201, bob.text
        await asyncio.sleep(0.1)
        assert not second.done()
        # Waiting on the slot, not on the gate: the first read alone holds one.
        assert app.state.upload_gate._value == routes.UPLOAD_CONCURRENCY - 1
    finally:
        release.set()
    assert (await first).status_code == 201
    assert (await second).status_code == 201
