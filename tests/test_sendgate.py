"""M8.9/M8.10: admission by attachment bytes. The gate itself — pass-through
under the budget, fair admission with an aged head taking priority, the
over-budget refusal, zero weight never waiting or counting, cancel while
queued holding nothing, the budget following the memory limit and the
upload cap — and through the routes: a send's weight from its rows, the
``queued`` notice on the stream when the gate is held, the weight released
once the response is open, the over-budget 422, compaction taking the same
gate (and sending notes when over budget), and a cancel while queued
rolling nothing back."""

import asyncio
from typing import Any

import httpx
import pytest
from conftest import as_user, png_bytes, seed_model, upload_attachment
from fake_openai import FakeOpenAI
from fastapi import FastAPI

from bungalow import limits, memory, sendgate

JSON = {"Content-Type": "application/json"}
GIB = 1024**3


def fixed_memory(monkeypatch: pytest.MonkeyPatch, gib: float) -> None:
    monkeypatch.setattr(memory, "limit_bytes", lambda: (int(gib * GIB), "cgroup"))


# --- the gate -----------------------------------------------------------------


MIB = 1024**2


def fixed_upload_cap(monkeypatch: pytest.MonkeyPatch, mb: int) -> None:
    monkeypatch.setattr(limits, "_upload_mb_in_force", mb)


async def test_fits_pass_at_once_and_zero_never_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed_memory(monkeypatch, 4)
    fixed_upload_cap(monkeypatch, 20)
    gate = sendgate.SendGate()
    # 4 GiB less the envelope: idle 100, two decodes 800, two renders 320,
    # four 20 MB upload reads at 2× = 160 → 2716 MiB for sends.
    assert gate.budget() == limits.send_budget(4 * GIB, 20) == 2460 * MIB
    assert gate.max_image_bytes() == 2460 * MIB // limits.WEIGHT_FACTOR
    assert sendgate.weight_of(1000) == 1000 * limits.WEIGHT_FACTOR
    assert await gate.acquire(0) == 0.0
    assert gate.in_flight == 0
    assert await gate.acquire(1000 * MIB) == 0.0
    assert await gate.acquire(1000 * MIB) == 0.0
    assert gate.in_flight == 2000 * MIB
    gate.release(1000 * MIB)
    gate.release(1000 * MIB)
    gate.release(0)
    assert gate.in_flight == 0


async def test_a_fitting_waiter_passes_a_heavier_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fair, not FIFO: a light send goes while a heavy one ahead of it waits
    for room — until the head has waited HEAD_PRIORITY_AFTER_S, after which
    nothing jumps it (a heavy send is never starved by light ones)."""
    fixed_memory(monkeypatch, 4)
    fixed_upload_cap(monkeypatch, 20)
    monkeypatch.setattr(sendgate, "HEAD_PRIORITY_AFTER_S", 0.2)
    gate = sendgate.SendGate()
    budget = gate.budget()
    big = budget * 7 // 10
    light = budget // 4
    await gate.acquire(big)
    order: list[str] = []

    async def taker(name: str, weight: int) -> None:
        await gate.acquire(weight)
        order.append(name)

    second = asyncio.create_task(taker("second", big))
    await asyncio.sleep(0.02)
    third = asyncio.create_task(taker("third", light))
    await asyncio.sleep(0.02)
    assert order == ["third"]  # fits beside the first: goes past the waiting second
    gate.release(light)
    gate.release(big)
    await asyncio.sleep(0.02)
    assert order == ["third", "second"]
    await asyncio.sleep(0.25)  # the head-in-waiting rule: an aged head is next
    fourth = asyncio.create_task(taker("fourth", big))  # waits: 0.7 + 0.7 > 1
    await asyncio.sleep(0.25)  # ...and has now waited past the priority age
    fifth = asyncio.create_task(taker("fifth", light))  # would fit, but the head is next
    await asyncio.sleep(0.02)
    assert order == ["third", "second"]
    gate.release(big)  # second's reply ended
    await asyncio.sleep(0.02)
    assert order == ["third", "second", "fourth", "fifth"]  # fourth first, then fifth fits too
    for task in (second, third, fourth, fifth):
        await asyncio.wait_for(task, 5)
    gate.release(big)
    gate.release(light)
    assert gate.in_flight == 0


async def test_heavier_than_the_budget_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed_memory(monkeypatch, 1)
    fixed_upload_cap(monkeypatch, 20)
    gate = sendgate.SendGate()
    assert gate.budget() == limits.SEND_BUDGET_FLOOR_BYTES  # 1 GiB: the envelope does not fit
    with pytest.raises(sendgate.OverBudget) as refused:
        await gate.acquire(2 * GIB)
    assert (refused.value.weight, refused.value.budget) == (2 * GIB, gate.budget())
    assert gate.in_flight == 0  # nothing was ever admitted "alone"
    assert gate._waiters == type(gate._waiters)()


async def test_a_waiter_the_shrunk_budget_can_never_hold_is_failed_not_stuck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The budget shrinks under a queued send (an admin raises the upload
    cap): it is refused from the queue, never left as an aged head that
    blocks every send behind it."""
    fixed_memory(monkeypatch, 4)
    fixed_upload_cap(monkeypatch, 20)
    monkeypatch.setattr(sendgate, "HEAD_PRIORITY_AFTER_S", 0.05)
    gate = sendgate.SendGate()
    budget = gate.budget()
    await gate.acquire(budget // 2)
    heavy = asyncio.create_task(gate.acquire(budget * 3 // 4))
    await asyncio.sleep(0.01)
    fixed_upload_cap(monkeypatch, 256)
    assert gate.budget() < budget * 3 // 4
    gate.release(budget // 2)
    with pytest.raises(sendgate.OverBudget):
        await asyncio.wait_for(heavy, 1)
    await asyncio.sleep(0.1)  # past the priority age: a stuck head would block this
    light = asyncio.create_task(gate.acquire(10 * MIB))
    await asyncio.sleep(0.01)
    assert light.done()
    gate.release(10 * MIB)
    assert gate.in_flight == 0 and not gate._waiters


async def test_release_never_goes_negative(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed_memory(monkeypatch, 2)
    fixed_upload_cap(monkeypatch, 20)
    gate = sendgate.SendGate()
    await gate.acquire(1000)
    gate.release(1000)
    gate.release(1000)  # a miswired double release
    assert gate.in_flight == 0
    # Admission is not skewed afterwards: a full budget still fills.
    await gate.acquire(gate.budget())
    late = asyncio.create_task(gate.acquire(1))
    await asyncio.sleep(0.02)
    assert not late.done()
    gate.release(gate.budget())
    await late
    gate.release(1)


async def test_a_cancelled_head_never_blocks_the_waiters_behind_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed_memory(monkeypatch, 4)
    fixed_upload_cap(monkeypatch, 20)
    gate = sendgate.SendGate()
    budget = gate.budget()
    await gate.acquire(budget * 9 // 10)
    heavy = asyncio.create_task(gate.acquire(budget * 9 // 10))  # the head, never fits now
    light = asyncio.create_task(gate.acquire(budget // 5))  # does not fit beside 0.9 either
    await asyncio.sleep(0.02)
    assert not light.done()
    heavy.cancel()  # the head is a corpse until its coroutine resumes
    gate.release(budget * 9 // 10)  # a release in that same tick
    await asyncio.sleep(0.02)
    assert light.done()  # admitted past the corpse
    with pytest.raises(asyncio.CancelledError):
        await heavy
    gate.release(budget // 5)
    assert gate.in_flight == 0


async def test_cancel_while_queued_holds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed_memory(monkeypatch, 2)
    fixed_upload_cap(monkeypatch, 20)
    gate = sendgate.SendGate()
    await gate.acquire(gate.budget())
    waiting = asyncio.create_task(gate.acquire(1024))
    await asyncio.sleep(0.02)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert gate._waiters == type(gate._waiters)()
    gate.release(gate.budget())
    assert gate.in_flight == 0


async def test_the_budget_follows_the_memory_limit_and_the_upload_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed_memory(monkeypatch, 2)
    fixed_upload_cap(monkeypatch, 20)
    gate = sendgate.SendGate()
    assert gate.budget() == 412 * MIB  # 2048 − (100 + 800 + 320 + 256 + 160)
    fixed_memory(monkeypatch, 8)
    assert gate.budget() == 6556 * MIB
    # A higher upload cap in force costs the sends its four 2× reads.
    fixed_upload_cap(monkeypatch, 256)
    assert gate.budget() == (8192 - 1476 - 2048) * MIB
    # Unknown cap (nothing has read the settings yet): the ceiling, the
    # conservative answer — at 8 GiB that is 500 MB (the hard cap).
    monkeypatch.setattr(limits, "_upload_mb_in_force", None)
    assert limits.upload_mb_in_force(8 * GIB) == 500
    assert gate.budget() == (8192 - 1476 - 4000) * MIB


async def test_an_admin_read_or_put_of_the_upload_cap_moves_the_budget(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap in force is remembered by ``limits.effective`` — every admin
    read and PUT refreshes it — so the gate follows a raised cap with no
    database read of its own, and a cleared override restores the room."""
    from conftest import as_admin

    fixed_memory(monkeypatch, 4)
    monkeypatch.setattr(limits, "_upload_mb_in_force", None)  # nothing has read the settings yet
    gate = sendgate.SendGate()
    assert gate.budget() == (4096 - 1476 - 4 * 2 * 256) * MIB  # the 4 GiB ceiling, assumed
    report = (await client.get("/api/admin/settings", headers=as_admin())).json()
    assert report["memory"]["send_budget_bytes"] == gate.budget() == 2460 * MIB  # the 20 MB default
    admin = as_admin()
    response = await client.put("/api/admin/settings", json={"max_upload_mb": 100}, headers=admin)
    assert response.status_code == 200, response.text
    assert response.json()["memory"]["send_budget_bytes"] == gate.budget() == 1820 * MIB
    assert gate.max_image_bytes() == 1820 * MIB // limits.WEIGHT_FACTOR
    response = await client.put("/api/admin/settings", json={"max_upload_mb": None}, headers=admin)
    assert response.json()["memory"]["send_budget_bytes"] == gate.budget() == 2460 * MIB


# --- through the routes ---------------------------------------------------------


async def start(client: httpx.AsyncClient) -> str:
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model"},
        headers=as_user("alice"),
    )
    assert response.status_code == 201
    return response.json()["id"]


async def send(
    client: httpx.AsyncClient, conversation_id: str, content: str, ids: list[str], *, stream: bool
) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": content, "attachment_ids": ids, "stream": stream},
        headers=as_user("alice"),
    )


def events_of(body: str) -> list[dict[str, Any]]:
    import json

    out: list[dict[str, Any]] = []
    for frame in body.strip().split("\n\n"):
        for line in frame.split("\n"):
            if line.startswith("data: "):
                out.append(json.loads(line[6:]))
    return out


async def test_a_send_weighs_its_images_and_returns_the_weight_by_the_reply_end(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app, vision=True)
    fixed_memory(monkeypatch, 4)
    gate = sendgate.SendGate()
    monkeypatch.setattr(sendgate, "gate", gate)
    seen: list[int] = []
    real_acquire = gate.acquire

    async def spy(weight: int) -> float:
        seen.append(weight)
        return await real_acquire(weight)

    monkeypatch.setattr(gate, "acquire", spy)
    conversation_id = await start(client)
    image = await upload_attachment(client, png_bytes((64, 64)), filename="a.png")
    response = await send(client, conversation_id, "look", [image["id"]], stream=False)
    assert response.status_code == 201, response.text
    assert seen == [image["size"] * sendgate.WEIGHT_FACTOR]
    assert gate.in_flight == 0  # released by the time the reply has ended
    # A text-only send weighs nothing and never touches the gate's count.
    response = await send(client, conversation_id, "again", [], stream=False)
    assert response.status_code == 201
    # The second send carries the image too (re-sent every turn): weighed again.
    assert seen[-1] == image["size"] * sendgate.WEIGHT_FACTOR


async def test_the_weight_is_released_once_the_response_is_open(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """M8.10: the images are resident only while the body is assembled and
    sent (measured); the gate returns the weight at the first event, while
    the reply is still streaming — not when it ends. The task's finally must
    then release nothing: a second release would log an over-release."""
    from test_streaming_routes import GatedFake

    await seed_model(app, vision=True)
    fixed_memory(monkeypatch, 4)
    gate = sendgate.SendGate()
    monkeypatch.setattr(sendgate, "gate", gate)
    seen: list[int] = []
    real_acquire = gate.acquire

    async def spy(weight: int) -> float:
        seen.append(weight)
        return await real_acquire(weight)

    monkeypatch.setattr(gate, "acquire", spy)
    parked = GatedFake(models=["test-model"])
    parked.gate_after = 2  # role + one delta flow, then parked mid-reply
    from bungalow.upstream import make_client

    app.state.http = make_client(app.state.settings, transport=parked.transport)
    conversation_id = await start(client)
    image = await upload_attachment(client, png_bytes((64, 64)), filename="a.png")
    with caplog.at_level("WARNING", logger="bungalow"):
        task = asyncio.create_task(
            send(client, conversation_id, "look", [image["id"]], stream=True)
        )
        for _ in range(200):
            await asyncio.sleep(0.01)
            if seen:
                break
        assert seen == [image["size"] * sendgate.WEIGHT_FACTOR]  # weighed by its rows
        await asyncio.sleep(0.2)
        assert gate.in_flight == 0  # the response is open: released while parked mid-stream
        parked.gate.set()
        response = await task
        assert response.status_code == 200
        assert gate.in_flight == 0
    assert not [r for r in caplog.records if "over-released" in r.getMessage()]


async def test_a_held_gate_queues_the_send_with_a_notice_then_lets_it_through(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app, vision=True)
    fixed_memory(monkeypatch, 1)  # budget 256 MiB
    gate = sendgate.SendGate()
    monkeypatch.setattr(sendgate, "gate", gate)
    monkeypatch.setattr(sendgate, "NOTICE_AFTER_S", 0.05)
    conversation_id = await start(client)
    image = await upload_attachment(client, png_bytes((64, 64)), filename="a.png")
    blocker = gate.budget()  # someone else holds the whole budget
    await gate.acquire(blocker)

    async def free_later() -> None:
        await asyncio.sleep(0.3)
        gate.release(blocker)

    freer = asyncio.create_task(free_later())
    response = await send(client, conversation_id, "look", [image["id"]], stream=True)
    await freer
    assert response.status_code == 200, response.text
    events = events_of(response.text)
    kinds = [e["type"] for e in events]
    assert "done" in kinds
    queued = [e for e in events if e["type"] == "notice" and e.get("code") == "queued"]
    assert len(queued) == 1
    assert queued[0]["detail"] == sendgate.QUEUED_NOTICE["detail"]
    first_reply = next(i for i, k in enumerate(kinds) if k != "notice")
    assert kinds.index("notice") < first_reply  # before any of the reply
    assert gate.in_flight == 0
    # The notice was live-only: the persisted turn carries no queued notice.
    detail = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    assert all(
        "queued" not in str(n) for m in detail.json()["messages"] for n in m.get("notices", [])
    )


async def test_the_buffered_response_carries_the_queued_notice_too(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app, vision=True)
    fixed_memory(monkeypatch, 1)
    gate = sendgate.SendGate()
    monkeypatch.setattr(sendgate, "gate", gate)
    monkeypatch.setattr(sendgate, "NOTICE_AFTER_S", 0.05)
    conversation_id = await start(client)
    image = await upload_attachment(client, png_bytes((64, 64)), filename="a.png")
    blocker = gate.budget()
    await gate.acquire(blocker)

    async def free_later() -> None:
        await asyncio.sleep(0.3)
        gate.release(blocker)

    freer = asyncio.create_task(free_later())
    response = await send(client, conversation_id, "look", [image["id"]], stream=False)
    await freer
    assert response.status_code == 201, response.text
    assert [n["code"] for n in response.json()["notices"]] == ["queued"]


async def test_weight_counts_pages_and_nothing_without_vision(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conftest import UPLOAD_HEADERS
    from pdf_fixtures import simple_pdf

    await seed_model(app, vision=True)
    fixed_memory(monkeypatch, 4)
    gate = sendgate.SendGate()
    monkeypatch.setattr(sendgate, "gate", gate)
    seen: list[int] = []
    real_acquire = gate.acquire

    async def spy(weight: int) -> float:
        seen.append(weight)
        return await real_acquire(weight)

    monkeypatch.setattr(gate, "acquire", spy)
    conversation_id = await start(client)
    uploaded = await client.post(
        "/api/attachments",
        files={"file": ("r.pdf", simple_pdf(2), "application/pdf")},
        data={"endpoint_id": "ep-1", "model": "test-model"},
        headers=as_user("alice") | UPLOAD_HEADERS,
    )
    assert uploaded.status_code == 201, uploaded.text
    body = uploaded.json()
    response = await send(client, conversation_id, "read", [body["id"]], stream=False)
    assert response.status_code == 201
    # The two page rows are weighed; the document row (never sent) is not.
    from bungalow.db import connect, db_path

    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute(
            "SELECT SUM(size) AS s FROM attachments WHERE source_id = ?", (body["id"],)
        )
        page_bytes = int((await cursor.fetchone())["s"])
    finally:
        await db.close()
    assert seen == [sendgate.weight_of(page_bytes)]
    # A model that lost vision sends notes, not bytes: the same conversation
    # now weighs nothing.
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("UPDATE model_settings SET vision = 0 WHERE model = 'test-model'")
        await db.commit()
    finally:
        await db.close()
    seen.clear()
    response = await send(client, conversation_id, "and now?", [], stream=False)
    assert response.status_code == 201, response.text
    assert seen == []  # zero weight never reaches the gate
    assert gate.in_flight == 0


async def test_no_notice_when_the_wait_is_short(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app, vision=True)
    fixed_memory(monkeypatch, 4)
    gate = sendgate.SendGate()
    monkeypatch.setattr(sendgate, "gate", gate)
    monkeypatch.setattr(sendgate, "NOTICE_AFTER_S", 5.0)
    conversation_id = await start(client)
    image = await upload_attachment(client, png_bytes((64, 64)), filename="a.png")
    response = await send(client, conversation_id, "look", [image["id"]], stream=True)
    assert response.status_code == 200
    assert not [e for e in events_of(response.text) if e.get("code") == "queued"]


async def test_cancel_while_queued_persists_nothing(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app, vision=True)
    fixed_memory(monkeypatch, 1)
    gate = sendgate.SendGate()
    monkeypatch.setattr(sendgate, "gate", gate)
    conversation_id = await start(client)
    image = await upload_attachment(client, png_bytes((64, 64)), filename="a.png")
    await gate.acquire(gate.budget())  # held for the whole test

    async def cancel_soon() -> None:
        await asyncio.sleep(0.2)
        response = await client.post(
            f"/api/conversations/{conversation_id}/cancel", headers=as_user("alice") | JSON
        )
        assert response.status_code == 200, response.text

    canceller = asyncio.create_task(cancel_soon())
    response = await send(client, conversation_id, "look", [image["id"]], stream=True)
    await canceller
    events = events_of(response.text)
    assert events[-1]["type"] == "cancelled"
    assert "delta" not in {e["type"] for e in events}
    detail = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    assert detail.json()["messages"] == []  # nothing persisted while queued
    assert detail.json()["draft"] == "look"  # the text came back as the draft
    assert gate.in_flight == gate.budget()  # only the blocker; the cancelled send holds nothing
    assert not gate._waiters


async def test_compaction_takes_the_gate(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bungalow import compaction

    await seed_model(app, vision=True, context_length=32768, max_output_tokens=2048)
    fixed_memory(monkeypatch, 4)
    gate = sendgate.SendGate()
    monkeypatch.setattr(sendgate, "gate", gate)
    seen: list[int] = []
    real_acquire = gate.acquire

    async def spy(weight: int) -> float:
        seen.append(weight)
        return await real_acquire(weight)

    monkeypatch.setattr(gate, "acquire", spy)
    conversation_id = await start(client)
    image = await upload_attachment(client, png_bytes((64, 64)), filename="a.png")
    # Enough exchanges for the ladder to have something to fold: the image
    # turn first, then plain ones.
    assert (
        await send(client, conversation_id, "see", [image["id"]], stream=False)
    ).status_code == 201
    for i in range(compaction.LADDER[0] + 1):
        assert (
            await send(client, conversation_id, f"turn {i}", [], stream=False)
        ).status_code == 201
    seen.clear()
    response = await client.post(
        f"/api/conversations/{conversation_id}/compact", headers=as_user("alice") | JSON
    )
    assert response.status_code == 202, response.text
    for _ in range(100):
        await asyncio.sleep(0.02)
        detail = (
            await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
        ).json()
        if not detail["generating"]:
            break
    assert detail["summary"] is not None
    # The summarization request carried the image (it precedes the cutoff): weighed.
    assert seen == [image["size"] * sendgate.WEIGHT_FACTOR]
    assert gate.in_flight == 0


async def test_a_send_over_the_budget_is_refused_and_persists_nothing(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_model(app, vision=True)
    fixed_memory(monkeypatch, 4)
    gate = sendgate.SendGate()
    monkeypatch.setattr(sendgate, "gate", gate)
    conversation_id = await start(client)
    image = await upload_attachment(client, png_bytes((64, 64)), filename="a.png")
    # The detail says what a send would carry and the most it may.
    detail = (
        await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    ).json()
    assert detail["context"]["image_bytes"] == 0
    assert detail["context"]["max_image_bytes"] == gate.max_image_bytes() > 0
    # Shrink the room under the image: refused before anything is written,
    # the numbers in the detail, the upload still unlinked for the next try.
    monkeypatch.setattr(gate, "max_image_bytes", lambda: image["size"] - 1)
    for stream in (False, True):
        response = await send(client, conversation_id, "look", [image["id"]], stream=stream)
        assert response.status_code == 422, response.text
        assert response.json()["detail"] == {
            "error": "images_over_budget",
            "image_bytes": image["size"],
            "max_image_bytes": image["size"] - 1,
        }
    assert not [r for r in fake_openai.requests if r.url.path.endswith("/chat/completions")]
    detail = (
        await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    ).json()
    assert detail["messages"] == []
    assert gate.in_flight == 0
    # Exactly at the most: admitted.
    monkeypatch.setattr(gate, "max_image_bytes", lambda: image["size"])
    response = await send(client, conversation_id, "look", [image["id"]], stream=False)
    assert response.status_code == 201, response.text
    detail = (
        await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    ).json()
    assert detail["context"]["image_bytes"] == image["size"]


async def test_compaction_over_the_budget_sends_the_images_as_notes(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The way out of an over-budget conversation: its compaction still runs,
    with the images as the non-vision notes, weighing nothing."""
    from bungalow import compaction
    from bungalow.turnrun import IMAGE_OMITTED_NOTE

    await seed_model(app, vision=True, context_length=32768, max_output_tokens=2048)
    fixed_memory(monkeypatch, 4)
    gate = sendgate.SendGate()
    monkeypatch.setattr(sendgate, "gate", gate)
    conversation_id = await start(client)
    image = await upload_attachment(client, png_bytes((64, 64)), filename="a.png")
    assert (
        await send(client, conversation_id, "see", [image["id"]], stream=False)
    ).status_code == 201
    for i in range(compaction.LADDER[0] + 1):
        assert (
            await send(client, conversation_id, f"turn {i}", [], stream=False)
        ).status_code == 201
    monkeypatch.setattr(gate, "max_image_bytes", lambda: image["size"] - 1)
    seen: list[int] = []
    real_acquire = gate.acquire

    async def spy(weight: int) -> float:
        seen.append(weight)
        return await real_acquire(weight)

    monkeypatch.setattr(gate, "acquire", spy)
    response = await client.post(
        f"/api/conversations/{conversation_id}/compact", headers=as_user("alice") | JSON
    )
    assert response.status_code == 202, response.text
    for _ in range(100):
        await asyncio.sleep(0.02)
        detail = (
            await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
        ).json()
        if not detail["generating"]:
            break
    assert detail["summary"] is not None
    assert seen == []  # zero weight never reaches the gate
    body = fake_openai.last_body()
    texts = [m["content"] for m in body["messages"] if isinstance(m["content"], str)]
    assert any(IMAGE_OMITTED_NOTE in text for text in texts)
    assert not any(isinstance(m["content"], list) for m in body["messages"])  # no image parts


async def test_a_budget_that_shrinks_under_a_queued_send_ends_it_with_the_refusal(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route's pre-check passed; by the time the task is admitted the
    budget is under the weight (an admin raised the upload cap). The gate
    raises OverBudget: the streamed send ends with the same refusal as a
    terminal event, the buffered one with the route's 422 shape, nothing
    persisted and the draft returned."""
    await seed_model(app, vision=True)
    fixed_memory(monkeypatch, 4)
    gate = sendgate.SendGate()
    monkeypatch.setattr(sendgate, "gate", gate)
    conversation_id = await start(client)
    image = await upload_attachment(client, png_bytes((64, 64)), filename="a.png")

    async def shrunk(weight: int) -> float:
        raise sendgate.OverBudget(weight, weight // 2)

    monkeypatch.setattr(gate, "acquire", shrunk)
    response = await send(client, conversation_id, "look", [image["id"]], stream=True)
    assert response.status_code == 200
    terminal = events_of(response.text)[-1]
    assert terminal["type"] == "error" and terminal["error"] == "images_over_budget"
    assert terminal["draft"] == "look"
    assert terminal["image_bytes"] == image["size"]
    weight = image["size"] * sendgate.WEIGHT_FACTOR
    assert terminal["max_image_bytes"] == weight // 2 // sendgate.WEIGHT_FACTOR
    response = await send(client, conversation_id, "look", [image["id"]], stream=False)
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error"] == "images_over_budget"
    assert response.json()["draft"] == "look"
    detail = (
        await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    ).json()
    assert detail["messages"] == []
    assert detail["draft"] == "look"
    assert gate.in_flight == 0
    assert not [r for r in fake_openai.requests if r.url.path.endswith("/chat/completions")]


async def test_a_request_out_with_no_first_event_earns_the_wait_line(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M8.14: the model is prefilling or busy — the same sentence as the
    gate's, coded `model_pending`, after MODEL_PENDING_AFTER_S with nothing
    back; a fast reply never shows it."""
    from test_attachments import wait_until
    from test_streaming_routes import GatedFake

    from bungalow.streamhub import hub
    from bungalow.upstream import make_client

    await seed_model(app)
    monkeypatch.setattr(sendgate, "MODEL_PENDING_AFTER_S", 0.05)
    parked = GatedFake(models=["test-model"])
    parked.gate_after = 0  # nothing back until released
    app.state.http = make_client(app.state.settings, transport=parked.transport)
    conversation_id = await start(client)

    async def release_later() -> None:
        await wait_until(
            lambda: (
                (running := hub.get(conversation_id)) is not None
                and any(e["type"] == "notice" for e in running.events)
            ),
            10,
        )
        await asyncio.sleep(0.2)  # time for a second line, which must not come
        parked.gate.set()

    releaser = asyncio.create_task(release_later())
    response = await send(client, conversation_id, "slow model", [], stream=True)
    await releaser
    assert response.status_code == 200, response.text
    events = events_of(response.text)
    pending = [e for e in events if e["type"] == "notice" and e.get("code") == "model_pending"]
    assert len(pending) == 1
    assert pending[0]["detail"] == sendgate.MODEL_PENDING_NOTICE["detail"]
    assert pending[0]["detail"] != sendgate.QUEUED_NOTICE["detail"]  # each wait its own line
    kinds = [e["type"] for e in events]
    assert kinds.index("notice") < next(i for i, k in enumerate(kinds) if k != "notice")
    # A fast reply: no wait line at all.
    parked.gate_after = None
    response = await send(client, conversation_id, "quick", [], stream=True)
    assert response.status_code == 200
    assert not [e for e in events_of(response.text) if e["type"] == "notice"]
    # And never persisted with the turn.
    detail = (
        await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    ).json()
    assert len(detail["messages"]) == 4


async def test_compaction_waiting_on_the_model_shows_the_same_line(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bungalow import compaction

    await seed_model(app, context_length=32768, max_output_tokens=2048)
    monkeypatch.setattr(sendgate, "MODEL_PENDING_AFTER_S", 0.05)
    conversation_id = await start(client)
    for i in range(compaction.LADDER[0] + 2):
        assert (
            await send(client, conversation_id, f"turn {i}", [], stream=False)
        ).status_code == 201
    fake_openai.delay_s = 0.4  # the summary request sits at the model
    response = await client.post(
        f"/api/conversations/{conversation_id}/compact", headers=as_user("alice") | JSON
    )
    assert response.status_code == 202, response.text
    seen: list[dict[str, Any]] = []
    async with client.stream(
        "GET", f"/api/conversations/{conversation_id}/stream", headers=as_user("alice")
    ) as stream:
        async for line in stream.aiter_lines():
            if line.startswith("data: "):
                import json

                seen.append(json.loads(line[6:]))
                if seen[-1]["type"] in ("compacted", "error"):
                    break
    assert seen[-1]["type"] == "compacted", seen
    assert [e for e in seen if e["type"] == "notice" and e.get("code") == "model_pending"]


async def test_the_wait_line_never_follows_a_reply_that_has_started(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The timer is cancelled at the first event: a reply that starts fast
    and then runs long past the threshold never earns the line."""
    from test_streaming_routes import GatedFake

    from bungalow.upstream import make_client

    await seed_model(app)
    monkeypatch.setattr(sendgate, "MODEL_PENDING_AFTER_S", 0.05)
    parked = GatedFake(models=["test-model"])
    parked.gate_after = 2  # the role and first content chunks out, then parked
    app.state.http = make_client(app.state.settings, transport=parked.transport)
    conversation_id = await start(client)

    async def release_later() -> None:
        await asyncio.sleep(0.3)
        parked.gate.set()

    releaser = asyncio.create_task(release_later())
    response = await send(client, conversation_id, "long reply", [], stream=True)
    await releaser
    events = events_of(response.text)
    assert events[0]["type"] == "content"
    assert not [e for e in events if e["type"] == "notice"]


def _noters() -> list[asyncio.Task[Any]]:
    return [
        t
        for t in asyncio.all_tasks()
        if getattr(t.get_coro(), "__qualname__", "").endswith(".note")
    ]


async def test_a_cancel_while_waiting_on_the_model_ends_the_timer(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelled before any event: the `cancelled` terminal alone, and the
    timer goes with the generation — left running, it would fire into a
    finished stream."""
    from test_attachments import wait_until
    from test_streaming_routes import GatedFake

    from bungalow.upstream import make_client

    await seed_model(app)
    monkeypatch.setattr(sendgate, "MODEL_PENDING_AFTER_S", 60)
    parked = GatedFake(models=["test-model"])
    parked.gate_after = 0
    app.state.http = make_client(app.state.settings, transport=parked.transport)
    conversation_id = await start(client)
    sending = asyncio.create_task(send(client, conversation_id, "held", [], stream=True))
    await wait_until(lambda: len(_noters()) == 1, 10)  # control: the timer is running
    response = await client.post(
        f"/api/conversations/{conversation_id}/cancel", headers=as_user("alice") | JSON
    )
    assert response.status_code == 200, response.text
    assert [e["type"] for e in events_of((await sending).text)] == ["cancelled"]
    await wait_until(lambda: _noters() == [], 10)
    parked.gate.set()


async def test_a_failure_that_lands_mid_wait_shows_no_line_during_its_rollback(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The timer expiring inside a failed send's rollback is not a wait: the
    error is the only event."""
    from bungalow import turnrun

    await seed_model(app)
    monkeypatch.setattr(sendgate, "MODEL_PENDING_AFTER_S", 0.05)
    original = turnrun._return_to_draft

    async def slow_return(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0.2)
        return await original(*args, **kwargs)

    monkeypatch.setattr(turnrun, "_return_to_draft", slow_return)
    fake_openai.fail_status = 400
    conversation_id = await start(client)
    response = await send(client, conversation_id, "refused", [], stream=True)
    assert [e["type"] for e in events_of(response.text)] == ["error"]
