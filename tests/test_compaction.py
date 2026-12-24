"""Compaction through the HTTP surface, plus the pure cutoff rule.

The rule: keep the last two exchanges verbatim, summarize what precedes them
(fewer than three user turns, or a summary already at that seam, means
nothing to compact). The payload after a compaction carries ONE system
message — the prompt and the block ``Summary of the conversation so far:``
— and the kept tail with its traces on a replaying row (the invariant the
invariant the measurement pinned: a trace-less assistant turn after the block kills
its reasoning). A compaction is a generation: sends 409 while it runs, the
cancel route aborts it, and nothing is written on cancel or failure.

Same interaction model as test_streaming_routes: the fake's NON-streaming
reply is gated to hold a compaction in flight. ``run_compaction`` parks a
reattach subscriber on the gated generation BEFORE releasing it, because the
compact route answers 202 as soon as the task is registered and a fast
reply would otherwise finish before any subscriber attaches (the client's
reattach-404-means-done rule covers that in production).
"""

import asyncio
from typing import Any

import httpx
import pytest
from conftest import as_user, png_bytes, seed_model, upload_attachment
from fastapi import FastAPI
from test_streaming_routes import (
    GatedFake,
    _GatedStream,
    get_detail,
    send,
    sse_events,
    wait_for,
    wait_subscribers,
    wait_upstream_completion_called,
)

from bungalow import attachments, compaction
from bungalow.db import connect, db_path
from bungalow.streamhub import Generation, hub
from bungalow.upstream import CLAMP_MARGIN_TOKENS, est_prompt_tokens

JSON = {"Content-Type": "application/json"}
PROMPT = {"name": "House", "body": "Answer briefly."}
BLOCK = compaction.SUMMARY_BLOCK_HEADER


class CompactFake(GatedFake):
    """GatedFake that also gates a scripted ``fail_status`` rejection of a
    chat completion (GatedFake gates only the success shapes), so a failed
    compaction can be observed by a subscriber attached before it ends."""

    def _handle(self, request: httpx.Request) -> httpx.Response:
        response = super()._handle(request)
        if (
            self.gate_after is not None
            and self.fail_status is not None
            and request.method == "POST"
            and request.url.path.endswith("/v1/chat/completions")
        ):
            return httpx.Response(
                response.status_code,
                headers=dict(response.headers),
                stream=_GatedStream([response.content], 0, self.gate),
            )
        return response


@pytest.fixture
def fake_openai() -> CompactFake:
    return CompactFake(models=["test-model"])


def _messages(roles: str) -> list[dict[str, str]]:
    """``"uaua"`` → message dicts with ids ``"0"``, ``"1"``, … in send order."""
    return [
        {"id": str(i), "role": "user" if r == "u" else "assistant"} for i, r in enumerate(roles)
    ]


async def compact(
    client: httpx.AsyncClient, conversation_id: str, uid: str = "alice"
) -> httpx.Response:
    # Bodyless, JSON content-type: exactly what the client sends.
    return await client.post(
        f"/api/conversations/{conversation_id}/compact", headers=as_user(uid) | JSON
    )


async def reattach(client: httpx.AsyncClient, conversation_id: str) -> list[dict[str, Any]]:
    response = await client.get(
        f"/api/conversations/{conversation_id}/stream", headers=as_user("alice")
    )
    assert response.status_code == 200, response.text
    return sse_events(response.text)


async def run_compaction(
    client: httpx.AsyncClient, fake: CompactFake, conversation_id: str
) -> list[dict[str, Any]]:
    """POST …/compact (asserting 202) and return the generation's events as
    a subscriber attached mid-flight sees them."""
    fake.gate_after = 0
    fake.gate = asyncio.Event()
    watcher: asyncio.Task[list[dict[str, Any]]] | None = None
    try:
        response = await compact(client, conversation_id)
        assert response.status_code == 202, response.text
        assert response.json() == {"ok": True}
        watcher = asyncio.create_task(reattach(client, conversation_id))
        await wait_subscribers(conversation_id, 1)
    finally:
        fake.gate.set()
        fake.gate_after = None
    return await watcher


async def exchanges(
    client: httpx.AsyncClient,
    fake: GatedFake,
    conversation_id: str,
    count: int,
    *,
    traces: bool = False,
    start: int = 1,
) -> None:
    """``count`` completed turns ``q<i>`` → ``a<i>`` (trace ``t<i>`` when asked)."""
    for i in range(start, start + count):
        deltas: list[Any] = [{"reasoning_content": f"t{i}"}] if traces else []
        fake.script_stream([*deltas, f"a{i}"])
        response = await send(client, conversation_id, f"q{i}")
        assert response.status_code == 201, response.text


async def summary_row(app: FastAPI, conversation_id: str) -> tuple[Any, Any, Any]:
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        cursor = await db.execute(
            "SELECT summary, summary_upto_message_id, summary_created_at FROM conversations"
            " WHERE id = ?",
            (conversation_id,),
        )
        return tuple(await cursor.fetchone())
    finally:
        await db.close()


async def new_conversation(client: httpx.AsyncClient, *, prompt: bool = True) -> str:
    body: dict[str, Any] = {"endpoint_id": "ep-1", "model": "test-model"}
    if prompt:
        body["system_prompt"] = PROMPT
    response = await client.post("/api/conversations", json=body, headers=as_user("alice"))
    assert response.status_code == 201, response.text
    return response.json()["id"]


def chat_bodies(fake: GatedFake) -> list[dict[str, Any]]:
    return fake.completion_bodies()


# --- the cutoff rule (pure) ------------------------------------------------------


@pytest.mark.parametrize(
    ("roles", "current", "expected"),
    [
        ("", None, None),
        ("u", None, None),
        ("ua", None, None),
        ("uau", None, None),  # two user turns, the second unanswered
        ("uaua", None, None),  # two exchanges: the kept tail would be everything
        ("uauau", None, "1"),  # three user turns, last unanswered: U[-2] is index 2
        ("uaua" + "ua", None, "1"),  # exactly three exchanges: keep q2/a2, q3/a3
        ("uaua" + "uaua", None, "3"),  # four: keep the last two, cut after a2
        ("uaua" + "ua", "1", None),  # recompaction, nothing new: unchanged seam
        ("uaua" + "uaua", "1", "3"),  # recompaction after a new exchange: moves
        ("uaua" + "ua", "3", None),  # a stored seam already past the rule's: stays
        ("uuuu", None, "1"),  # unanswered runs still count user turns
    ],
)
def test_cutoff_rule(roles: str, current: str | None, expected: str | None) -> None:
    assert compaction.new_cutoff(_messages(roles), current) == expected


def test_cutoff_keeps_exactly_two_exchanges() -> None:
    """The kept tail is U[-2] onward: for N exchanges the cutoff is the reply
    to U[-3] — never the one before U[-1] (one exchange kept) and never
    before U[-3] (three kept)."""
    for exchanges_count in range(3, 8):
        messages = _messages("ua" * exchanges_count)
        cutoff = compaction.new_cutoff(messages, None)
        covered, kept = compaction.split_at_cutoff(messages, cutoff)
        assert [m["role"] for m in kept] == ["user", "assistant"] * 2
        assert len(covered) == 2 * (exchanges_count - 2)


def test_split_and_system_content() -> None:
    messages = _messages("uaua")
    assert compaction.split_at_cutoff(messages, None) == ([], messages)
    assert compaction.split_at_cutoff(messages, "nope") == ([], messages)
    assert compaction.split_at_cutoff(messages, "1") == (messages[:2], messages[2:])
    assert compaction.system_content(None, None) is None
    assert compaction.system_content("p", None) == "p"
    assert compaction.system_content(None, "s") == f"{BLOCK}\ns"
    assert compaction.system_content("p", "s") == f"p\n\n{BLOCK}\ns"
    assert compaction.system_content("p", "") == "p"  # an empty summary is no summary


# --- the route: success, the payload, the wire --------------------------------------------


async def test_compact_writes_the_summary_and_the_payload_carries_the_block(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 3)
    detail = await get_detail(client, conversation_id)
    ids = [m["id"] for m in detail["messages"]]
    assert detail["summary"] is None

    fake_openai.script("Alice asked q1, the assistant said a1.")
    events = await run_compaction(client, fake_openai, conversation_id)
    assert [e["type"] for e in events] == ["compacted"]
    assert events[0]["upto_message_id"] == ids[1]  # a1: the reply to U[-3]
    created_at = events[0]["created_at"]

    # The summarization request: prompt, the covered turns only, the
    # instruction as the final user turn; non-streaming with compaction's
    # OWN budget: the smallest of the row's cap (4096), what the
    # request leaves in the window, and what the result can hold — room
    # (8192 − 4352 = 3840) minus the system prompt and the kept tail.
    request = chat_bodies(fake_openai)[-1]
    assert request["stream"] is True
    kept_tail = [
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "q3"},
        {"role": "assistant", "content": "a3"},
    ]
    system_tokens = est_prompt_tokens([{"role": "system", "content": PROMPT["body"]}])
    overhead = compaction.SUMMARY_BLOCK_OVERHEAD_TOKENS + compaction.NEXT_TURN_ALLOWANCE_TOKENS
    assert request["max_tokens"] == 3840 - system_tokens - est_prompt_tokens(kept_tail) - overhead
    assert compaction.SUMMARY_MIN_TOKENS <= request["max_tokens"] < 4096
    assert request["messages"] == [
        {"role": "system", "content": PROMPT["body"]},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": compaction.SUMMARY_INSTRUCTION},
    ]

    # Three columns, one write.
    assert await summary_row(app, conversation_id) == (
        "Alice asked q1, the assistant said a1.",
        ids[1],
        created_at,
    )
    detail = await get_detail(client, conversation_id)
    assert detail["summary"] == {
        "text": "Alice asked q1, the assistant said a1.",
        "upto_message_id": ids[1],
        "created_at": created_at,
    }
    assert detail["generating"] is False and detail["generating_kind"] is None
    # The transcript is untouched: every message still served.
    assert [m["content"] for m in detail["messages"]] == ["q1", "a1", "q2", "a2", "q3", "a3"]

    # The next send: ONE system message carrying prompt + block, the covered
    # turns gone, the kept tail verbatim, then the new turn.
    fake_openai.script_stream(["a4"])
    assert (await send(client, conversation_id, "q4")).status_code == 201
    sent = fake_openai.last_body()["messages"]
    assert sent == [
        {
            "role": "system",
            "content": f"{PROMPT['body']}\n\n{BLOCK}\nAlice asked q1, the assistant said a1.",
        },
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "q3"},
        {"role": "assistant", "content": "a3"},
        {"role": "user", "content": "q4"},
    ]
    assert [m["role"] for m in sent].count("system") == 1
    assert not any(BLOCK in m["content"] for m in sent if m["role"] != "system")


async def test_compact_reply_can_be_read_after_the_fact(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """Without a subscriber (the real client may attach late): the route
    still answers 202, the write lands, and the reattach reads 404 — the
    client's "already done, refetch" case — with the detail carrying it."""
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 3)
    fake_openai.script("Summary.")
    response = await compact(client, conversation_id)
    assert response.status_code == 202 and response.json() == {"ok": True}

    async def settled() -> Any:
        detail = await get_detail(client, conversation_id)
        return None if detail["generating"] else detail

    detail = await wait_for(settled)
    assert detail["summary"]["text"] == "Summary."
    response = await client.get(
        f"/api/conversations/{conversation_id}/stream", headers=as_user("alice")
    )
    assert response.status_code == 404


async def test_block_stands_alone_without_a_system_prompt(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    await seed_model(app)
    conversation_id = await new_conversation(client, prompt=False)
    await exchanges(client, fake_openai, conversation_id, 3)
    fake_openai.script("Summary text.")
    events = await run_compaction(client, fake_openai, conversation_id)
    assert [e["type"] for e in events] == ["compacted"]
    # No prompt: the summarization request has no system message at all.
    assert chat_bodies(fake_openai)[-1]["messages"][0] == {"role": "user", "content": "q1"}
    fake_openai.script_stream(["a4"])
    assert (await send(client, conversation_id, "q4")).status_code == 201
    sent = fake_openai.last_body()["messages"]
    assert sent[0] == {"role": "system", "content": f"{BLOCK}\nSummary text."}
    assert [m["content"] for m in sent[1:]] == ["q2", "a2", "q3", "a3", "q4"]


async def test_replay_invariant_every_kept_assistant_turn_carries_its_trace(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """On a ``resend_reasoning`` row, after compaction every assistant
    message in the payload carries ``reasoning_content`` — the summarization
    request included. Measured: kept turns WITHOUT traces stop the model's
    reasoning for the rest of the conversation."""
    await seed_model(app, preset="dial_reasoning_effort_replay")
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 3, traces=True)
    fake_openai.script("Summary.")
    events = await run_compaction(client, fake_openai, conversation_id)
    assert [e["type"] for e in events] == ["compacted"]
    request = chat_bodies(fake_openai)[-1]
    # Compaction runs at the row's LOWEST level, never its default —
    # at "high" the default spent the whole cap thinking (measured).
    assert request["reasoning_effort"] == "low"
    replayed = [m.get("reasoning_content") for m in request["messages"] if m["role"] == "assistant"]
    assert replayed == ["t1"]

    fake_openai.script_stream([{"reasoning_content": "t4"}, "a4"])
    assert (await send(client, conversation_id, "q4")).status_code == 201
    sent = fake_openai.last_body()["messages"]
    assistants = [m for m in sent if m["role"] == "assistant"]
    assert [m["reasoning_content"] for m in assistants] == ["t2", "t3"]
    assert all(m["reasoning_content"] for m in assistants)
    assert sent[0]["role"] == "system" and BLOCK in sent[0]["content"]
    assert "reasoning_content" not in sent[0]


async def test_recompaction_folds_the_old_summary_and_moves_the_seam(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 3)
    fake_openai.script("First summary.")
    assert [e["type"] for e in await run_compaction(client, fake_openai, conversation_id)] == [
        "compacted"
    ]
    first = await summary_row(app, conversation_id)

    # Nothing new: the seam would not move.
    response = await compact(client, conversation_id)
    assert response.status_code == 422
    assert response.json()["detail"] == {"error": "nothing_to_compact"}

    await exchanges(client, fake_openai, conversation_id, 1, start=4)
    ids = [m["id"] for m in (await get_detail(client, conversation_id))["messages"]]
    fake_openai.script("Second summary.")
    events = await run_compaction(client, fake_openai, conversation_id)
    assert events[0]["type"] == "compacted" and events[0]["upto_message_id"] == ids[3]
    # The request saw the OLD block in the system message and only the turns
    # between the old seam and the new one.
    request = chat_bodies(fake_openai)[-1]
    assert request["messages"] == [
        {"role": "system", "content": f"{PROMPT['body']}\n\n{BLOCK}\nFirst summary."},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": compaction.SUMMARY_INSTRUCTION},
    ]
    second = await summary_row(app, conversation_id)
    assert second[0] == "Second summary." and second[1] == ids[3]
    assert second[2] > first[2]
    fake_openai.script_stream(["a5"])
    assert (await send(client, conversation_id, "q5")).status_code == 201
    sent = fake_openai.last_body()["messages"]
    assert sent[0]["content"].endswith(f"{BLOCK}\nSecond summary.")
    assert [m["content"] for m in sent[1:]] == ["q3", "a3", "q4", "a4", "q5"]


# --- refusals ------------------------------------------------------------------------------


async def test_nothing_to_compact_under_three_exchanges(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    await seed_model(app)
    conversation_id = await new_conversation(client)
    for count in (0, 1, 1):  # 0, 1, 2 exchanges
        if count:
            await exchanges(client, fake_openai, conversation_id, 1, start=count)
        before = len(fake_openai.requests)
        response = await compact(client, conversation_id)
        assert response.status_code == 422, response.text
        assert response.json()["detail"] == {"error": "nothing_to_compact"}
        assert len(fake_openai.requests) == before  # no probe, no completion
    assert await summary_row(app, conversation_id) == (None, None, None)


async def test_compact_409_when_the_model_is_unavailable(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 3)
    # A listing that names another model but not this one: definitive at
    # once. (An EMPTY one right after the exchanges would be inside the
    # endpoint's busy tail — availability.EndpointActivity — and proceed.)
    fake_openai.models = ["another-model"]
    response = await compact(client, conversation_id)
    assert response.status_code == 409
    assert response.json()["detail"] == {"error": "model_unavailable", "reason": "model_not_listed"}
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("UPDATE model_settings SET enabled = 0")
        await db.commit()
    finally:
        await db.close()
    response = await compact(client, conversation_id)
    assert response.json()["detail"] == {"error": "model_unavailable", "reason": "model_disabled"}
    assert await summary_row(app, conversation_id) == (None, None, None)
    assert all(body["stream"] is True for body in chat_bodies(fake_openai))  # no summarization


async def test_compact_proceeds_on_an_inconclusive_probe(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """A 504 listing is inconclusive (the router reached the model): the
    compaction goes ahead like a send would — the request is the probe."""
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 3)
    fake_openai.models_status = 504
    fake_openai.models_body = {"error": {"code": "upstream_timeout"}}
    fake_openai.script("Summary.")
    events = await run_compaction(client, fake_openai, conversation_id)
    assert [e["type"] for e in events] == ["compacted"]
    assert (await summary_row(app, conversation_id))[0] == "Summary."


async def test_compact_is_owner_scoped(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 3)
    assert (await compact(client, conversation_id, uid="bob")).status_code == 404
    assert (await compact(client, "nope")).status_code == 404


# --- a compaction is a generation ------------------------------------------------------------


async def _kind_is(conversation_id: str, kind: str) -> bool:
    generation = hub.get(conversation_id)
    return generation is not None and not generation.done and generation.kind == kind


async def test_compaction_holds_the_slot_and_sends_are_409(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 3)
    fake_openai.gate_after = 0  # park the buffered summary reply
    fake_openai.script("Late summary.")
    assert (await compact(client, conversation_id)).status_code == 202
    try:
        await wait_upstream_completion_called(fake_openai)
        detail = await get_detail(client, conversation_id)
        assert detail["generating"] is True
        assert detail["generating_kind"] == "compaction"
        assert "generating_since" in detail
        assert detail["summary"] is None  # nothing written yet
        for streamed in (False, True):
            response = await send(client, conversation_id, "impatient", stream=streamed)
            assert response.status_code == 409
            assert response.json()["detail"] == {"error": "already_generating"}
        response = await compact(client, conversation_id)
        assert response.status_code == 409
        assert response.json()["detail"] == {"error": "already_generating"}
        watcher = asyncio.create_task(reattach(client, conversation_id))
        await wait_subscribers(conversation_id, 1)
    finally:
        fake_openai.gate.set()
        fake_openai.gate_after = None
    assert [e["type"] for e in await watcher] == ["compacted"]
    detail = await get_detail(client, conversation_id)
    assert detail["generating"] is False and detail["generating_kind"] is None
    assert detail["summary"]["text"] == "Late summary."

    # And a send holds the slot against a compaction, labelled as a send.
    fake_openai.gate = asyncio.Event()
    fake_openai.gate_after = 1
    fake_openai.script_stream(["a4"])
    task = asyncio.create_task(send(client, conversation_id, "q4", stream=True))
    try:
        await wait_for(lambda: _kind_is(conversation_id, "send"))
        assert (await get_detail(client, conversation_id))["generating_kind"] == "send"
        response = await compact(client, conversation_id)
        assert response.status_code == 409
        assert response.json()["detail"] == {"error": "already_generating"}
    finally:
        fake_openai.gate.set()
    assert sse_events((await task).text)[-1]["type"] == "done"


async def test_cancel_writes_nothing_and_emits_cancelled(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 3)
    fake_openai.gate_after = 0
    fake_openai.script("Never stored.")
    assert (await compact(client, conversation_id)).status_code == 202
    try:
        await wait_upstream_completion_called(fake_openai)
        watcher = asyncio.create_task(reattach(client, conversation_id))
        await wait_subscribers(conversation_id, 1)
        response = await client.post(
            f"/api/conversations/{conversation_id}/cancel", json={}, headers=as_user("alice")
        )
        assert response.status_code == 200 and response.json() == {"cancelled": True}
        # No draft on a compaction's cancel: nothing was rolled back.
        assert await watcher == [{"type": "cancelled"}]
    finally:
        fake_openai.gate.set()
        fake_openai.gate_after = None
    assert await summary_row(app, conversation_id) == (None, None, None)
    detail = await get_detail(client, conversation_id)
    assert detail["summary"] is None and detail["generating"] is False
    assert detail["draft"] is None
    # The slot is free again, and nothing of the aborted request lingers.
    fake_openai.script("Stored this time.")
    events = await run_compaction(client, fake_openai, conversation_id)
    assert [e["type"] for e in events] == ["compacted"]
    assert (await summary_row(app, conversation_id))[0] == "Stored this time."


async def test_upstream_failure_or_empty_reply_writes_nothing(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 3)

    fake_openai.fail_status = 502
    fake_openai.fail_body = {"error": {"code": "upstream_error", "message": "q1 leaked"}}
    assert await run_compaction(client, fake_openai, conversation_id) == [
        {
            "type": "error",
            "error": "upstream_rejected",
            "status": 502,
            "code": "upstream_error",
            "detail": "upstream rejected (502)",
        }
    ]
    assert await summary_row(app, conversation_id) == (None, None, None)
    fake_openai.fail_status = fake_openai.fail_body = None

    # Empty content — all reasoning, or nothing at all — is a failure, not
    # an empty block that would erase the covered turns for nothing.
    for scripted in ("", "<think>only thoughts</think>", "   "):
        fake_openai.script(scripted)
        assert await run_compaction(client, fake_openai, conversation_id) == [
            {
                "type": "error",
                "error": "upstream_rejected",
                "status": 200,
                "code": None,
                "detail": "the model returned an empty summary",
            }
        ]
        assert await summary_row(app, conversation_id) == (None, None, None)

    # The probe fails first now (definitive): 409, still nothing written.
    fake_openai.down = True
    response = await compact(client, conversation_id)
    assert response.status_code == 409
    assert response.json()["detail"]["reason"] == "endpoint_unreachable"
    assert await summary_row(app, conversation_id) == (None, None, None)
    fake_openai.down = False
    assert (await get_detail(client, conversation_id))["summary"] is None


async def test_a_cut_off_summary_is_a_failure_and_writes_nothing(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """A reply that stopped at the output cap (``finish_reason: "length"``)
    is refused like an empty one. The write is irreversible in practice — a
    recompaction needs the cutoff to MOVE, and no route clears a summary —
    so a half-sentence would stand in for the covered turns for good."""
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 3)

    fake_openai.script("They agreed the plan was to", finish_reason="length")
    assert await run_compaction(client, fake_openai, conversation_id) == [
        {
            "type": "error",
            "error": "upstream_rejected",
            "status": 200,
            "code": None,
            "detail": "the model's summary was cut off at the length limit",
        }
    ]
    assert await summary_row(app, conversation_id) == (None, None, None)
    assert (await get_detail(client, conversation_id))["summary"] is None

    # The control: the same text finishing normally is stored.
    fake_openai.script("They agreed the plan was to ship.")
    assert [e["type"] for e in await run_compaction(client, fake_openai, conversation_id)] == [
        "compacted"
    ]
    assert (await summary_row(app, conversation_id))[0] == "They agreed the plan was to ship."


async def test_compaction_refuses_a_payload_that_no_longer_fits(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """The summarization payload gets the send path's fit check, against the
    same room. An admin lowering ``context_length`` under a grown
    conversation makes every send overflow AND every compaction — the
    remedy the overflow notice offers — a certain upstream rejection;
    refused with the numbers instead, and nothing transmitted."""
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 3)
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("UPDATE model_settings SET context_length = 400, max_output_tokens = 100")
        await db.commit()
    finally:
        await db.close()

    sent_before = len(chat_bodies(fake_openai))
    response = await compact(client, conversation_id)
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "context_overflow"
    # The reservation is the cap plus the clamp margin, room the rest.
    assert (detail["room"], detail["context_length"], detail["reserved"]) == (44, 400, 356)
    assert detail["estimate"] > detail["room"]
    # Not transmitted: the point of the check is the request never leaving.
    assert len(chat_bodies(fake_openai)) == sent_before
    assert await summary_row(app, conversation_id) == (None, None, None)


async def test_unplaceable_summary_is_ignored(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """The seam message gone (SET NULL, migration 007): the summary applies
    nowhere — full history on the wire, ``summary`` null on the detail."""
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 3)
    fake_openai.script("Summary.")
    assert [e["type"] for e in await run_compaction(client, fake_openai, conversation_id)] == [
        "compacted"
    ]
    seam = (await summary_row(app, conversation_id))[1]
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("DELETE FROM messages WHERE id = ?", (seam,))
        await db.commit()
    finally:
        await db.close()
    assert (await summary_row(app, conversation_id))[1] is None
    detail = await get_detail(client, conversation_id)
    assert detail["summary"] is None
    fake_openai.script_stream(["a4"])
    assert (await send(client, conversation_id, "q4")).status_code == 201
    sent = fake_openai.last_body()["messages"]
    assert sent[0] == {"role": "system", "content": PROMPT["body"]}
    assert [m["content"] for m in sent[1:]] == ["q1", "q2", "a2", "q3", "a3", "q4"]


# --- the detail's context (the meter's input) --------------------------------------------------


async def test_context_measured_from_usage_then_estimate_after_compaction(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    await seed_model(app)
    conversation_id = await new_conversation(client)
    window = {
        "context_length": 8192,
        "max_output_tokens": 4096,
        "reserved": 4096 + CLAMP_MARGIN_TOKENS,  # M5.2: what every gate holds back
        "waiting_mail_estimate": 0,  # a Simple chat never has mail waiting
    }
    # No reply yet: the whole would-be payload is estimated — the prompt.
    detail = await get_detail(client, conversation_id)
    # M8.10: the image numbers ride along; the budget depends on the host.
    assert detail["context"].pop("image_bytes") == 0
    assert isinstance(detail["context"].pop("max_image_bytes"), int)
    assert detail["context"] == {
        **window,
        "measured": None,
        "added_estimate": len(PROMPT["body"]) // 4,
        "source": "estimate",
    }

    reply = "x" * 40  # 10 tokens by chars // 4
    fake_openai.script_stream([reply])
    assert (await send(client, conversation_id, "q1")).status_code == 201
    detail = await get_detail(client, conversation_id)
    assistant = detail["messages"][1]
    # The fake counts every message's chars // 4: prompt + "q1".
    assert assistant["prompt_tokens"] == (len(PROMPT["body"]) + 2) // 4
    detail["context"].pop("image_bytes")
    detail["context"].pop("max_image_bytes")
    assert detail["context"] == {
        **window,
        "measured": assistant["prompt_tokens"],
        "added_estimate": 10,  # the reply's own text, not in its prompt count
        "source": "usage",
    }

    # Two more exchanges, then a compaction: the last count describes a
    # payload that shrank — back to an estimate of the compacted payload.
    await exchanges(client, fake_openai, conversation_id, 2, start=2)
    fake_openai.script("S" * 20)
    assert [e["type"] for e in await run_compaction(client, fake_openai, conversation_id)] == [
        "compacted"
    ]
    detail = await get_detail(client, conversation_id)
    expected_payload = [
        {"role": "system", "content": f"{PROMPT['body']}\n\n{BLOCK}\n{'S' * 20}"},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "q3"},
        {"role": "assistant", "content": "a3"},
    ]
    detail["context"].pop("image_bytes")
    detail["context"].pop("max_image_bytes")
    assert detail["context"] == {
        **window,
        "measured": None,
        "added_estimate": est_prompt_tokens(expected_payload),
        "source": "estimate",
    }
    assert detail["messages"][-1]["prompt_tokens"] is not None  # the row keeps its count

    # The next reply measures the compacted payload: usage again.
    fake_openai.script_stream(["a4"])
    assert (await send(client, conversation_id, "q4")).status_code == 201
    detail = await get_detail(client, conversation_id)
    latest = detail["messages"][-1]
    assert detail["context"]["source"] == "usage"
    assert detail["context"]["measured"] == latest["prompt_tokens"]
    # The reply's own text — within the one token the whole-payload floor
    # guard (prompt_size never reckons below est_prompt_tokens of the whole,
    # which floors the SUM of chars) can add on a payload this small.
    own = est_prompt_tokens([{"role": "assistant", "content": "a4"}])
    assert own <= detail["context"]["added_estimate"] <= own + 1


async def test_gate_and_clamp_follow_the_measured_count_not_the_estimate(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """M5.2: the send gate reckons the payload as the meter does — the latest
    reply's measured ``prompt_tokens`` plus the estimate of the rest — so an
    engine count far above the chars // 4 estimate (template overhead, a
    tokenizer that disagrees) refuses a send the estimate would have let
    through, with the meter's number in the detail; and an admitted send
    carries the WHOLE cap on the wire, the clamp having nothing to bite."""
    await seed_model(app, context_length=8192, max_output_tokens=1000)
    conversation_id = await new_conversation(client)
    fake_openai.script_stream(["a1"])
    assert (await send(client, conversation_id, "q1")).status_code == 201
    assert fake_openai.last_body()["max_tokens"] == 1000  # the whole cap, not clamped

    # The engine's count for that request, planted far above the estimate:
    # room is 8192 - (1000 + 256) = 6936, and 7000 + the reply + this turn
    # exceeds it while the estimate is a few dozen tokens.
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(
            "UPDATE messages SET prompt_tokens = 7000 WHERE conversation_id = ?"
            " AND role = 'assistant'",
            (conversation_id,),
        )
        await db.commit()
    finally:
        await db.close()
    detail = await get_detail(client, conversation_id)
    assert detail["context"]["measured"] == 7000
    meter_total = 7000 + detail["context"]["added_estimate"]

    sent_before = len(chat_bodies(fake_openai))
    response = await send(client, conversation_id, "q2")
    assert response.status_code == 422, response.text
    overflow = response.json()["detail"]
    assert overflow["error"] == "context_overflow"
    assert (overflow["room"], overflow["reserved"]) == (8192 - 1256, 1256)
    # The gate's estimate is the measured prefix plus the estimate of the reply
    # and this turn together (chars // 4 floors the SUM, so "a1" + "q2" is 1,
    # where the meter's reply-only part was 0 and the client adds the draft).
    assert overflow["estimate"] == 7000 + est_prompt_tokens(
        [{"role": "assistant", "content": "a1"}, {"role": "user", "content": "q2"}]
    )
    assert overflow["estimate"] >= meter_total
    assert len(chat_bodies(fake_openai)) == sent_before  # nothing transmitted

    # Control: the same conversation with the count back at the estimate sends,
    # and the wire cap is again the whole cap — the clamp uses the same
    # reckoning as the gate, so an admitted send is never degraded.
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(
            "UPDATE messages SET prompt_tokens = 6000 WHERE conversation_id = ?"
            " AND role = 'assistant'",
            (conversation_id,),
        )
        await db.commit()
    finally:
        await db.close()
    fake_openai.script_stream(["a2"])
    assert (await send(client, conversation_id, "q2")).status_code == 201
    assert fake_openai.last_body()["max_tokens"] == 1000


async def test_context_estimate_when_usage_never_arrives_and_counts_replayed_traces(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    await seed_model(app, preset="dial_reasoning_effort_replay")
    conversation_id = await new_conversation(client, prompt=False)
    fake_openai.stream_usage = False  # a shim that ignores include_usage
    trace = "t" * 80
    fake_openai.script_stream([{"reasoning_content": trace}, "a1"])
    assert (await send(client, conversation_id, "q1")).status_code == 201
    detail = await get_detail(client, conversation_id)
    assert detail["messages"][1]["prompt_tokens"] is None
    assert detail["context"]["measured"] is None
    assert detail["context"]["source"] == "estimate"
    # The whole would-be payload, trace included (the row replays it).
    assert detail["context"]["added_estimate"] == est_prompt_tokens(
        [
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1", "reasoning_content": trace},
        ]
    )
    # With usage back, the added part is the latest reply's text PLUS its trace.
    fake_openai.stream_usage = True
    fake_openai.script_stream([{"reasoning_content": trace}, "a2"])
    assert (await send(client, conversation_id, "q2")).status_code == 201
    detail = await get_detail(client, conversation_id)
    assert detail["context"]["source"] == "usage"
    own = est_prompt_tokens([{"role": "assistant", "content": "a2", "reasoning_content": trace}])
    assert own <= detail["context"]["added_estimate"] <= own + 1  # the floor guard's ±1


async def test_context_null_once_the_row_is_gone(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    await seed_model(app)
    conversation_id = await new_conversation(client)
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("DELETE FROM model_settings")
        await db.commit()
    finally:
        await db.close()
    detail = await get_detail(client, conversation_id)
    assert detail["context"] is None and detail["reasoning"] is None


async def test_usage_unsolicited_captured_and_non_int_stored_null(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """The endpoint's ``send_include_usage`` off drops ``stream_options``
    from sends; a usage frame the engine volunteers is still stored (real
    data); a count that is not an int lands NULL."""
    await seed_model(app)
    conversation_id = await new_conversation(client, prompt=False)
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute("UPDATE endpoints SET send_include_usage = 0")
        await db.commit()
    finally:
        await db.close()
    fake_openai.script_stream(["a1"])
    assert (await send(client, conversation_id, "q1")).status_code == 201
    assert "stream_options" not in fake_openai.last_body()
    assert (await get_detail(client, conversation_id))["messages"][1]["prompt_tokens"] is None

    fake_openai.stream_usage_unsolicited = True
    fake_openai.script_stream(["a2"])
    response = await send(client, conversation_id, "q2")
    assert response.status_code == 201
    assert "stream_options" not in fake_openai.last_body()
    assert response.json()["assistant_message"]["prompt_tokens"] == (2 + 2 + 2) // 4
    assert response.json()["user_message"]["prompt_tokens"] is None

    fake_openai.usage_extra = {"prompt_tokens": "not a count"}
    fake_openai.script_stream(["a3"])
    response = await send(client, conversation_id, "q3", stream=True)
    done = sse_events(response.text)[-1]
    assert done["type"] == "done" and done["prompt_tokens"] is None
    assert (await get_detail(client, conversation_id))["messages"][-1]["prompt_tokens"] is None

    # Out of SQLite's INTEGER range: an int by type, unstorable in fact. The
    # INSERT happens past the persistence barrier, so letting it through
    # would cost the user the reply they just watched arrive — the guard is
    # at the boundary instead, and the reply lands with no count.
    fake_openai.usage_extra = {"prompt_tokens": 2**70}
    fake_openai.script_stream(["a4"])
    response = await send(client, conversation_id, "q4", stream=True)
    events = sse_events(response.text)
    assert [e["type"] for e in events] == ["content", "done"]
    assert events[-1]["prompt_tokens"] is None
    detail = await get_detail(client, conversation_id)
    assert detail["messages"][-1]["content"] == "a4"
    assert detail["messages"][-1]["prompt_tokens"] is None
    assert detail["context"]["source"] == "estimate" and detail["context"]["measured"] is None


async def test_detail_estimate_charges_attachments_without_reading_their_files(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: CompactFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The estimate branch charges the counts stored at upload: no image is
    decoded and no text file re-read on a detail GET (which happens on open
    and after every generation), while both charges stay in the number —
    the image's fixed estimate and the text's stored one, within a token or
    two of the fenced block the send actually transmits."""
    await seed_model(app, vision=True)
    conversation_id = await new_conversation(client, prompt=False)
    fake_openai.stream_usage = False  # no usage ⇒ the estimate branch
    body = "t" * 400
    image = await upload_attachment(client, png_bytes(), filename="p.png")
    text = await upload_attachment(client, body.encode(), filename="log.txt")
    fake_openai.script_stream(["a1"])
    response = await send(client, conversation_id, "q1", attachment_ids=[image["id"], text["id"]])
    assert response.status_code == 201, response.text

    reads: list[str] = []

    async def record(kind: str) -> str:
        reads.append(kind)
        return ""

    monkeypatch.setattr(attachments, "read_data_url", lambda *a, **k: record("image"))
    monkeypatch.setattr(attachments, "read_text", lambda *a, **k: record("text"))
    detail = await get_detail(client, conversation_id)
    assert reads == []

    context = detail["context"]
    assert context["source"] == "estimate" and context["measured"] is None
    charged = attachments.CHARS_PER_TOKEN * int(text["token_estimate"])
    assert context["added_estimate"] == (len("q1") + charged + len("a1")) // 4 + (
        attachments.IMAGE_TOKEN_ESTIMATE
    )
    # And it stands in for the real payload: the fence and the filename are
    # the only characters the stored count does not reconstruct.
    real = [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "q1" + attachments.inline_text_block("log.txt", body, preceding="q1"),
                },
                {"type": "image_url", "image_url": {"url": ""}},
            ],
        },
        {"role": "assistant", "content": "a1"},
    ]
    assert abs(context["added_estimate"] - est_prompt_tokens(real)) <= 10


# --- M5.3: the cutoff ladder, compaction's own level and budget -----------------


def _msgs(roles: str) -> list[dict[str, str]]:
    return [
        {"id": f"m{i}", "role": "user" if r == "u" else "assistant"} for i, r in enumerate(roles)
    ]


def test_cutoff_for_each_rung() -> None:
    three = _msgs("uauaua")  # m0..m5: U at 0, 2, 4
    assert compaction.cutoff_for(three, 2, None) == "m1"  # before U[-2] (m2)
    assert compaction.cutoff_for(three, 1, None) == "m3"  # before U[-1] (m4)
    assert compaction.cutoff_for(three, 0, None) == "m5"  # the last message
    assert compaction.new_cutoff(three, None) == "m1"  # the old rule IS rung 2
    # Too short for a rung: 2 user turns have no rung-2 seam, one has no rung-1.
    two = _msgs("uaua")
    assert compaction.cutoff_for(two, 2, None) is None
    assert compaction.cutoff_for(two, 1, None) == "m1"
    assert compaction.cutoff_for(_msgs("ua"), 1, None) is None
    assert compaction.cutoff_for(_msgs("ua"), 0, None) == "m1"
    assert compaction.cutoff_for([], 0, None) is None
    # The seam must MOVE: a summary already at m3 leaves rungs 2 and 1 nothing,
    # rung 0 still moves.
    assert compaction.cutoff_for(three, 2, "m3") is None
    assert compaction.cutoff_for(three, 1, "m3") is None
    assert compaction.cutoff_for(three, 0, "m3") == "m5"
    assert compaction.cutoff_for(three, 0, "m5") is None


def _rung(kept: int, prompt: int, tail: int) -> compaction.Rung:
    return compaction.Rung(kept, f"c{kept}", prompt, tail)


def test_plan_takes_the_normal_rung_when_usable_and_descends_only_on_necessity() -> None:
    kw = {"room": 3840, "cap": 4096, "margin": 256, "context_length": 8192, "system_tokens": 40}
    # Normal: rung 2 leaves min(4096, 8192-500-256, 3840-40-300-272) = 3228 — the
    # result ceiling holds back the block's overhead and a next turn's allowance.
    chosen = compaction.plan(
        [_rung(2, 500, 300), _rung(1, 700, 100), _rung(0, 800, 0)],
        fits_now=True,
        has_summary=False,
        **kw,
    )
    assert (chosen.kept, chosen.cutoff_id, chosen.budget, chosen.blocked) == (2, "c2", 3228, None)
    assert chosen.estimate == 500
    # A tail that leaves rung 2 under the minimum: rung 1 is taken — even
    # though the conversation still fits (necessity is about the RESULT).
    chosen = compaction.plan(
        [_rung(2, 500, 3000), _rung(1, 3400, 100), _rung(0, 3500, 0)],
        fits_now=True,
        has_summary=False,
        **kw,
    )
    assert (chosen.kept, chosen.budget, chosen.blocked) == (1, 3428, None)  # 3840-40-100-272
    # ...and rung 0 when rung 1's tail is the problem too.
    chosen = compaction.plan(
        [_rung(2, 500, 3300), _rung(1, 600, 3000), _rung(0, 3600, 0)],
        fits_now=True,
        has_summary=False,
        **kw,
    )
    assert (chosen.kept, chosen.budget, chosen.blocked) == (0, 3528, None)  # 3840-40-0-272
    # No rung leaves a budget: no_room, with the last examined request's size
    # — a request over the room stops the descent (they only grow).
    chosen = compaction.plan(
        [_rung(2, 3900, 300), _rung(1, 3950, 100)], fits_now=False, has_summary=False, **kw
    )
    assert (chosen.blocked, chosen.estimate) == ("no_room", 3900)
    # Budgets 528 / 1528 / 3028 down the ladder: rung 2 is under the
    # minimum, rung 1 is the first usable one — the descent is about the
    # budget each rung leaves, not about the request fitting alone.
    chosen = compaction.plan(
        [_rung(2, 3000, 3000), _rung(1, 3300, 2000), _rung(0, 3700, 500)],
        fits_now=False,
        has_summary=False,
        **kw,
    )
    assert (chosen.kept, chosen.budget, chosen.blocked) == (1, 1528, None)
    # A budget under the minimum at every rung: no_room.
    chosen = compaction.plan(
        [_rung(2, 3000, 3000), _rung(1, 3300, 2900), _rung(0, 3700, 2800)],
        fits_now=False,
        has_summary=False,
        **kw,
    )
    assert (chosen.blocked, chosen.estimate) == ("no_room", 3700)


def test_plan_greys_out_when_the_normal_rung_is_absent_and_the_conversation_fits() -> None:
    kw = {"room": 3840, "cap": 4096, "margin": 256, "context_length": 8192, "system_tokens": 40}
    # Rung 2 absent (too short, or its seam would not move): with the
    # conversation still fitting, lower rungs are NOT consulted — compacting
    # harder on demand re-summarizes the summary and loses fidelity.
    lower = [_rung(1, 500, 100), _rung(0, 600, 0)]
    assert compaction.plan(lower, fits_now=True, has_summary=False, **kw).blocked == "too_short"
    assert compaction.plan(lower, fits_now=True, has_summary=True, **kw).blocked == "unchanged"
    assert compaction.plan([], fits_now=False, has_summary=True, **kw).blocked == "unchanged"
    # Necessity: the conversation no longer fits, so the lower rungs serve.
    chosen = compaction.plan(lower, fits_now=False, has_summary=True, **kw)
    assert (chosen.kept, chosen.blocked) == (1, None)


async def _detail_compact(client: httpx.AsyncClient, conversation_id: str) -> dict[str, Any]:
    return (await get_detail(client, conversation_id))["compact"]


async def test_detail_compact_object_and_the_normal_rung_on_the_wire(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """The detail's ``compact`` is what the compact route will do; the
    request goes out at the row's lowest level with the plan's budget; the
    ``compacted`` event names the rung."""
    await seed_model(app, preset="dial_reasoning_effort_replay")
    conversation_id = await new_conversation(client)
    assert await _detail_compact(client, conversation_id) == {
        "kept_exchanges": None,
        "cutoff_id": None,
        "blocked": "too_short",
    }
    await exchanges(client, fake_openai, conversation_id, 3, traces=True)
    plan = await _detail_compact(client, conversation_id)
    ids = [m["id"] for m in (await get_detail(client, conversation_id))["messages"]]
    assert plan == {"kept_exchanges": 2, "cutoff_id": ids[1], "blocked": None}

    fake_openai.script("Summary.")
    events = await run_compaction(client, fake_openai, conversation_id)
    assert events[0]["type"] == "compacted" and events[0]["kept_exchanges"] == 2
    request = chat_bodies(fake_openai)[-1]
    assert request["reasoning_effort"] == "low"  # lowest of low/medium/high, not the default
    assert compaction.SUMMARY_MIN_TOKENS <= request["max_tokens"] <= 4096
    # Right after: the normal seam would not move and the conversation fits.
    assert await _detail_compact(client, conversation_id) == {
        "kept_exchanges": None,
        "cutoff_id": None,
        "blocked": "unchanged",
    }


async def test_ladder_descends_to_one_exchange_when_the_normal_result_would_not_fit(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """A huge second-to-last reply: keeping the last two exchanges leaves no
    room for a summary (room 3840 on the seed), so the plan keeps ONE — the
    exchange the user is in the middle of — and the request covers a2."""
    await seed_model(app)  # 8192 / 4096: room 3840
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 1)
    fake_openai.script_stream(["x" * 12_000])  # a2: 3000 tokens
    assert (await send(client, conversation_id, "q2")).status_code == 201
    await exchanges(client, fake_openai, conversation_id, 1, start=3)
    ids = [m["id"] for m in (await get_detail(client, conversation_id))["messages"]]
    plan = await _detail_compact(client, conversation_id)
    assert plan["kept_exchanges"] == 1 and plan["blocked"] is None
    assert plan["cutoff_id"] == ids[3]  # a2: the seam sits before q3

    fake_openai.script("Summary.")
    events = await run_compaction(client, fake_openai, conversation_id)
    assert events[0]["type"] == "compacted" and events[0]["kept_exchanges"] == 1
    assert events[0]["upto_message_id"] == ids[3]
    request = chat_bodies(fake_openai)[-1]
    covered = [m["content"][:2] for m in request["messages"] if m["role"] != "system"]
    assert covered == ["q1", "a1", "q2", "xx", "Su"]  # a2's bulk is summarized, q3/a3 kept
    assert request["max_tokens"] >= compaction.SUMMARY_MIN_TOKENS
    # The result: system + summary + q3/a3 — the next send fits.
    fake_openai.script_stream(["a4"])
    assert (await send(client, conversation_id, "q4")).status_code == 201


async def test_ladder_descends_to_zero_when_even_the_last_exchange_is_too_big(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """A huge LAST reply: no tail can be kept; the seam lands after the final
    message and the next send carries only the system block."""
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 2)
    fake_openai.script_stream(["y" * 12_000])  # a3: 3000 tokens
    assert (await send(client, conversation_id, "q3")).status_code == 201
    ids = [m["id"] for m in (await get_detail(client, conversation_id))["messages"]]
    plan = await _detail_compact(client, conversation_id)
    assert (plan["kept_exchanges"], plan["cutoff_id"], plan["blocked"]) == (0, ids[-1], None)

    fake_openai.script("Summary.")
    events = await run_compaction(client, fake_openai, conversation_id)
    assert events[0]["kept_exchanges"] == 0 and events[0]["upto_message_id"] == ids[-1]
    fake_openai.script_stream(["a4"])
    assert (await send(client, conversation_id, "q4")).status_code == 201
    payload = chat_bodies(fake_openai)[-1]["messages"]
    assert [m["role"] for m in payload] == ["system", "user"]
    assert BLOCK in payload[0]["content"] and payload[1]["content"] == "q4"
    # Nothing left to compact until two new exchanges exist.
    assert (await _detail_compact(client, conversation_id))["blocked"] == "unchanged"


async def test_no_room_at_any_rung_is_a_typed_422_with_the_lowest_request(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """When even the rung-0 request does not fit the window, one pass cannot
    compact the conversation: 422 context_overflow with that request's
    size, and nothing transmitted."""
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 2)
    fake_openai.script_stream(["z" * 12_000])
    assert (await send(client, conversation_id, "q3")).status_code == 201
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        await db.execute(
            "UPDATE model_settings SET context_length = 4000, max_output_tokens = 1500"
        )
        await db.commit()
    finally:
        await db.close()
    assert (await _detail_compact(client, conversation_id))["blocked"] == "no_room"
    sent_before = len(chat_bodies(fake_openai))
    response = await compact(client, conversation_id)
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "context_overflow"
    assert (detail["room"], detail["reserved"]) == (4000 - 1756, 1756)
    assert detail["estimate"] > detail["room"]
    assert len(chat_bodies(fake_openai)) == sent_before


async def test_lower_rungs_are_never_offered_on_demand(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """Two exchanges, fitting comfortably: rung 1 could move the seam, but
    the normal rung is absent and nothing forces a descent — too_short, and
    the route refuses the same way."""
    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 2)
    assert (await _detail_compact(client, conversation_id))["blocked"] == "too_short"
    response = await compact(client, conversation_id)
    assert response.status_code == 422 and response.json()["detail"] == {
        "error": "nothing_to_compact"
    }


async def test_summarization_request_carries_the_real_attachments(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    """The request sent upstream is the REAL assembly — the text file's
    content and the image's data URL — not the estimate-only twin the plan
    is sized with (filler text, empty image URLs — which was once what went
    out). The instruction asks the model to keep every fact,
    so a fact that lives only in an attachment must reach it."""
    await seed_model(app, vision=True)
    conversation_id = await new_conversation(client, prompt=False)
    text = await upload_attachment(
        client, b"SECRET-FACT: the dock opens at 06:40", filename="note.txt"
    )
    image = await upload_attachment(client, png_bytes(), filename="p.png")
    fake_openai.script_stream(["a1"])
    assert (
        await send(client, conversation_id, "q1", attachment_ids=[text["id"], image["id"]])
    ).status_code == 201
    await exchanges(client, fake_openai, conversation_id, 2, start=2)
    fake_openai.script("Summary.")
    events = await run_compaction(client, fake_openai, conversation_id)
    assert events[0]["type"] == "compacted"
    request = chat_bodies(fake_openai)[-1]
    first = request["messages"][0]
    assert first["role"] == "user"
    parts = first["content"]
    texts = "".join(p["text"] for p in parts if p["type"] == "text")
    assert "SECRET-FACT: the dock opens at 06:40" in texts
    assert "xxxx" not in texts
    urls = [p["image_url"]["url"] for p in parts if p["type"] == "image_url"]
    assert len(urls) == 1 and urls[0].startswith("data:image/")


async def test_stop_during_the_compaction_preflight_answers_cancelled(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: GatedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bungalow.routes import conversations as conversations_module

    await seed_model(app)
    conversation_id = await new_conversation(client)
    await exchanges(client, fake_openai, conversation_id, 3)
    entered = asyncio.Event()
    release = asyncio.Event()
    real = conversations_module.check_availability

    async def parked(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        await release.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(conversations_module, "check_availability", parked)
    requests_before = len(fake_openai.requests)
    task = asyncio.create_task(compact(client, conversation_id))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        response = await client.post(
            f"/api/conversations/{conversation_id}/cancel", json={}, headers=as_user("alice")
        )
        assert response.status_code == 200
    finally:
        release.set()
    response = await task
    assert response.json() == {"cancelled": True}
    assert await summary_row(app, conversation_id) == (None, None, None)
    assert not any(
        r.url.path == "/v1/chat/completions" for r in fake_openai.requests[requests_before:]
    )
    assert hub.get(conversation_id) is None or hub.get(conversation_id).done
    assert hub._preflights == {}


async def test_a_summary_cut_off_is_refused_and_none_of_it_is_shown(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: CompactFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_tool_loop import answer, project_chat, send, sse, wait_until

    _, chat = await project_chat(app, client)
    for n in range(6):
        answer(fake_openai, f"answer {n}")
        assert (await send(client, chat, f"question {n}")).status_code == 201
    gate = asyncio.Event()
    fake_openai.script_stream(
        ["They spoke", gate, " of"], finish_reason=None, done_frame=False
    )
    url = f"/api/conversations/{chat}"
    started = await client.post(f"{url}/compact", json={}, headers=as_user("alice"))
    assert started.status_code == 202, started.text
    attached: list[int] = []
    subscribe = Generation.subscribe

    def counted(self: Generation, start: int = 0) -> Any:
        attached.append(start)
        return subscribe(self, start)

    monkeypatch.setattr(Generation, "subscribe", counted)
    reading = asyncio.create_task(client.get(f"{url}/stream", headers=as_user("alice")))
    await wait_until(lambda: bool(attached))
    gate.set()
    events = sse(await reading)
    assert [e["type"] for e in events if e["type"] in ("content", "reasoning")] == []
    assert events[-1]["type"] == "error"
    assert (await client.get(url, headers=as_user("alice"))).json()["summary"] is None


async def test_stop_ends_a_summary_on_its_way(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: CompactFake
) -> None:
    from test_tool_loop import answer, bodies, project_chat, send, wait_until

    _, chat = await project_chat(app, client)
    for n in range(6):
        answer(fake_openai, f"answer {n}")
        assert (await send(client, chat, f"question {n}")).status_code == 201
    fake_openai.script_stream(["They spoke", asyncio.Event(), " of"])
    url = f"/api/conversations/{chat}"
    await client.post(f"{url}/compact", json={}, headers=as_user("alice"))
    await wait_until(lambda: len(bodies(fake_openai)) == 7)  # the summary is asked for
    stopped = await client.post(f"{url}/cancel", json={}, headers=as_user("alice"))
    assert stopped.status_code == 200, stopped.text
    for _ in range(200):
        detail = (await client.get(url, headers=as_user("alice"))).json()
        if not detail["generating"]:
            break
        await asyncio.sleep(0.01)
    assert (detail["generating"], detail["summary"]) == (False, None)
