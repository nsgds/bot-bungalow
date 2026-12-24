"""An ok write's content replays as sent within its own reply, up to
``WRITE_REPLAY_CAP`` characters, and as its stand-in in every later reply,
over the cap, in a relayed turn, and in a request the raw replay would put
over the room; the step's reckoning stays at the stand-in."""

import json
from typing import Any

import httpx
import pytest
from conftest import as_user
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_files_upload import query
from test_tool_loop import answer, bodies, call, chat, project_chat, rows, step
from test_write_loop import tool_rows

from bungalow import toolloop, tools, turnrun

BODY = "".join(f"body line {n}\n" for n in range(150))
STAND_IN = (
    f"[150 lines, {tools._size(len(BODY))}, saved as version 1 of a.md; read_file shows them]"
)


async def send(
    client: httpx.AsyncClient, conversation_id: str, content: str = "go"
) -> httpx.Response:
    return await client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": content},
        headers=as_user("alice"),
    )


def written(body: dict[str, Any], call_id: str = "w1") -> str:
    for message in body["messages"]:
        for tool_call in message.get("tool_calls") or ():
            if tool_call["id"] == call_id:
                return json.loads(tool_call["function"]["arguments"])["content"]
    raise AssertionError(f"{call_id} not replayed")


def stored(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"id": "c", "name": name, "arguments": json.dumps(arguments)}


async def three_replies(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> list[dict[str, Any]]:
    """Reply 1 writes a.md; replies 2 and 3 only answer. The requests that
    replay the write: reply 1's second, then reply 2's and reply 3's."""
    _, conversation_id = await project_chat(app, client)
    step(fake_openai, call("write_file", {"path": "a.md", "content": BODY}, call_id="w1"))
    answer(fake_openai, "written")
    answer(fake_openai, "two")
    answer(fake_openai, "three")
    for _ in range(3):
        response = await send(client, conversation_id)
        assert response.status_code == 201, response.text
    requests = bodies(fake_openai)
    return [requests[1], requests[2], requests[3]]


def test_raw_replay_needs_the_running_reply_and_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(toolloop, "WRITE_REPLAY_CAP", 100)
    small = stored("write_file", {"path": "a.md", "content": "x" * 100})
    appended = stored("append_file", {"path": "a.md", "text": "x" * 100})
    large = stored("append_file", {"path": "a.md", "text": "x" * 101})
    edit = stored("edit_file", {"path": "a.md", "old_text": "a", "new_text": "b"})
    assert toolloop.replays_raw(small, running=True)
    assert toolloop.replays_raw(appended, running=True)
    assert not toolloop.replays_raw(small, running=False)
    assert not toolloop.replays_raw(large, running=True)
    assert not toolloop.replays_raw(edit, running=True)
    # The step's reckoning: the stand-in, what the fallback delivers.
    assert toolloop.replayed_step([small]) == [
        toolloop.replayed_call(small, number=toolloop.LONGEST_NUMBER)
    ]


async def test_a_write_replays_as_sent_in_its_reply_and_as_the_stand_in_after(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    requests = await three_replies(app, client, fake_openai)
    assert [written(request) for request in requests] == [BODY, STAND_IN, STAND_IN]


async def test_a_write_over_the_cap_replays_the_stand_in_in_its_reply_too(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(toolloop, "WRITE_REPLAY_CAP", len(BODY) - 1)
    requests = await three_replies(app, client, fake_openai)
    assert [written(request) for request in requests] == [STAND_IN] * 3


async def test_every_part_of_a_reply_replays_as_sent_until_it_ends(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(app, client)
    more = "".join(f"more line {n}\n" for n in range(40))
    step(fake_openai, call("write_file", {"path": "a.md", "content": BODY}, call_id="w1"))
    step(fake_openai, call("append_file", {"path": "a.md", "text": more}, call_id="a1"))
    answer(fake_openai, "written")
    answer(fake_openai, "two")
    for _ in range(2):
        assert (await send(client, conversation_id)).status_code == 201
    requests = bodies(fake_openai)

    def appended(body: dict[str, Any]) -> str:
        for message in body["messages"]:
            for tool_call in message.get("tool_calls") or ():
                if tool_call["id"] == "a1":
                    return json.loads(tool_call["function"]["arguments"])["text"]
        raise AssertionError("a1 not replayed")

    assert written(requests[1]) == BODY
    assert written(requests[2]) == BODY
    assert appended(requests[2]) == more
    assert written(requests[3]) == STAND_IN
    assert appended(requests[3]).startswith("[40 lines, ")


async def test_an_ok_write_in_a_relayed_turn_replays_the_stand_in_in_its_reply(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = turnrun._relayed_turns

    def every_turn(message_rows: Any, carried: Any) -> set[Any]:
        return set(real(message_rows, carried)) | {
            turnrun._row_field(row, "turn_id") for row in message_rows
        }

    monkeypatch.setattr(turnrun, "_relayed_turns", every_turn)
    _, conversation_id = await project_chat(app, client)
    step(fake_openai, call("write_file", {"path": "a.md", "content": BODY}, call_id="w1"))
    answer(fake_openai, "written")
    assert (await send(client, conversation_id)).status_code == 201
    assert written(bodies(fake_openai)[1]) == STAND_IN


async def test_a_write_refused_for_room_replays_as_not_saved_in_its_reply(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(
        app, client, context_length=24576, max_output_tokens=8192
    )
    big = "".join(f"a long line of the report, number {n:04d}\n" for n in range(300))
    step(fake_openai, call("write_file", {"path": "big.md", "content": big}, call_id="w1"))
    answer(fake_openai, "no room")
    response = await send(client, conversation_id, content="x" * 51000)
    assert response.status_code == 201, response.text
    (refused,) = tool_rows(await rows(app, conversation_id))
    assert refused["content"].startswith(tools.NO_ROOM_WRITE_TEXT), refused["content"]
    assert written(bodies(fake_openai)[-1]) == "[300 lines, 11.4 KB; not saved]"


async def test_a_small_window_writes_a_long_file_in_parts_with_its_writes_as_stand_ins(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id = await project_chat(
        app, client, context_length=32768, max_output_tokens=8192
    )
    parts = [
        "".join(f"part {p} line {n:03d} of the long report\n" for n in range(210))
        for p in range(10)
    ]
    assert all(7000 < len(part) <= toolloop.WRITE_REPLAY_CAP for part in parts)
    step(fake_openai, call("write_file", {"path": "a.md", "content": parts[0]}, call_id="w0"))
    for p in range(1, 10):
        step(fake_openai, call("append_file", {"path": "a.md", "text": parts[p]}, call_id=f"w{p}"))
    answer(fake_openai, "written")
    response = await send(client, conversation_id, content="word " * 8000)
    assert response.status_code == 201, response.text
    assert response.json()["assistant_message"]["content"] == "written"
    assert [row["tool_status"] for row in tool_rows(await rows(app, conversation_id))] == [
        "ok"
    ] * 10
    requests = bodies(fake_openai)
    assert written(requests[1], "w0") == parts[0]
    assert written(requests[-1], "w0").startswith("[210 lines, ")
    # Its last request carried no write as sent: nothing comes off its count.
    assert await last_excess(app, conversation_id) is None


async def last_excess(app: FastAPI, conversation_id: str) -> int | None:
    ((excess,),) = await query(
        app,
        "SELECT raw_write_excess FROM messages WHERE conversation_id = ? AND role = 'assistant'"
        " ORDER BY created_at DESC, rowid DESC LIMIT 1",
        conversation_id,
    )
    return excess


async def written_reply(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    project_id: str | None = None,
    **seed: Any,
) -> tuple[str, str, dict[str, Any]]:
    """A reply that writes six parts of about 7,900 characters, then answers
    (in a new chat of ``project_id``, else of a new project); the chat's id
    and its detail after it."""
    if project_id is None:
        project_id, conversation_id = await project_chat(app, client, **seed)
    else:
        conversation_id = await chat(client, project_id)
    parts = ["".join(f"p{p} {n:03d} " + "x" * 40 + "\n" for n in range(160)) for p in range(6)]
    step(fake_openai, call("write_file", {"path": "a.md", "content": parts[0]}, call_id="w0"))
    for p in range(1, 6):
        step(fake_openai, call("append_file", {"path": "a.md", "text": parts[p]}, call_id=f"w{p}"))
    answer(fake_openai, "written")
    assert (await send(client, conversation_id)).status_code == 201
    detail = await client.get(f"/api/conversations/{conversation_id}", headers=as_user("alice"))
    return project_id, conversation_id, detail.json()


async def test_after_a_reply_the_meter_counts_its_writes_as_stand_ins(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, raw_id, raw = await written_reply(app, client, fake_openai)
    excess = await last_excess(app, raw_id) or 0
    assert excess > 10000
    with monkeypatch.context() as patched:
        patched.setattr(turnrun, "WRITE_EXCESS_SHARE", 4)
        whole = (await client.get(f"/api/conversations/{raw_id}", headers=as_user("alice"))).json()
    monkeypatch.setattr(toolloop, "WRITE_REPLAY_CAP", 0)
    _, standing_id, standing = await written_reply(app, client, fake_openai, project_id)
    assert await last_excess(app, standing_id) is None

    def total(detail: dict[str, Any]) -> int:
        return detail["context"]["measured"] + detail["context"]["added_estimate"]

    # All of the estimate off: the stand-ins' count, within rounding; never
    # the raw text's ~12k tokens.
    assert abs(total(whole) - total(standing)) <= 20, (total(whole), total(standing))
    # Three quarters off: the measured count errs high by the rest (the total
    # never goes below the whole-payload estimate either way).
    kept = excess - excess * turnrun.WRITE_EXCESS_SHARE // 4
    assert raw["context"]["measured"] - whole["context"]["measured"] == kept
    assert total(raw) >= total(whole)


async def test_after_a_reply_a_send_that_fits_its_stand_ins_is_accepted(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    _, conversation_id, detail = await written_reply(
        app, client, fake_openai, context_length=32768, max_output_tokens=8192
    )
    used = detail["context"]["measured"] + detail["context"]["added_estimate"]
    room = 32768 - 8192
    assert used < room - 12000
    answer(fake_openai, "read it")
    response = await send(client, conversation_id, content="x" * 4 * (room - used - 3000))
    assert response.status_code == 201, response.text
