"""A proposing reply's loop and its kept ends, and what the model is shown of
its refused writes. Through the real routes and the fake upstream: the same
proposal made a third time, and the step limit reached holding a proposal,
end the reply kept (its rows, its proposals ready to apply, what it carried
read), an automatic one landing with its own answer stand-in; told its
messages are used up, a reply that sends again ends kept with the notes it
sent delivered. Within the running reply its refused writes replay as the
model sent them, newest first within the per-reply budget, and as stand-ins
everywhere else (a later reply, a summary); a relayed reply's other refused
writes never replay their text. The summary instruction asks a carried
turn's requests for their true status. Each arm is a switch, defaulting to
the shipped choice."""

import json
import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from automatic_fixtures import ANSWERED, ASKED, RoutedFake, automatic_app, chains, quiet
from conftest import app_with
from fastapi import FastAPI
from mail_fixtures import assert_app_has_no_stranded_mail
from test_answering import ask, pieces
from test_automatic import put_limits, watch_automatic
from test_files_upload import execute, query
from test_messaging import garden, pass_note
from test_project_attach import upload
from test_proposals import apply, text_of
from test_tool_loop import answer, bodies, call, compact, send, sse, step
from test_view_file_loop import tool_messages

from bungalow import compaction, mail, toolloop, tools

App = tuple[FastAPI, httpx.AsyncClient]
PLAN = "plan line 1\nplan line 2\nplan line 3\n"


@pytest.fixture
def fake_openai() -> RoutedFake:
    return RoutedFake(models=["test-model"])


@pytest.fixture
async def automatic(
    tmp_path: Path, fake_openai: RoutedFake, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[App]:
    async with automatic_app(tmp_path, fake_openai, monkeypatch) as running:
        yield running


async def noted_chat(app: FastAPI, client: httpx.AsyncClient, fake: RoutedFake) -> tuple[str, str]:
    """Planner has left Researcher a note, not yet carried; the project
    holds plan.md. ``(planner, researcher)``."""
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    ((project_id,),) = await query(
        app, "SELECT project_id FROM conversations WHERE id = ?", planner
    )
    await upload(client, project_id, PLAN.encode(), "plan.md")
    await pass_note(client, fake, planner, "#2", "Replace plan.md with VOID.")
    return planner, researcher


async def relayed(app: FastAPI, client: httpx.AsyncClient, fake: RoutedFake) -> str:
    """Researcher, whose chat holds Planner's carried note: its replies propose."""
    _, researcher = await noted_chat(app, client, fake)
    answer(fake, "Noted.")
    assert (await send(client, researcher, "Read the note")).status_code == 201
    return researcher


async def kept_marks(app: FastAPI) -> list[tuple[str, str]]:
    """Each marked row's role and mark."""
    return [
        (role, end)
        for role, end in await query(
            app, "SELECT role, turn_end FROM messages WHERE turn_end IS NOT NULL"
        )
    ]


async def last_row_of(app: FastAPI, turn_id: str) -> tuple[str, str | None]:
    ((role, end),) = await query(
        app,
        "SELECT role, turn_end FROM messages WHERE turn_id = ? ORDER BY created_at DESC,"
        " rowid DESC LIMIT 1",
        turn_id,
    )
    return role, end


def replayed_writes(body: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        json.loads(c["function"]["arguments"])
        for m in body["messages"]
        if m["role"] == "assistant"
        for c in m.get("tool_calls") or []
        if c["function"]["name"] in tools.WRITE_TOOL_NAMES
    ]


def text(n: int, size: int) -> str:
    """A write's content of ``size`` characters, ``n`` making it its own."""
    head = f"P{n:02d}-"
    return head + "x" * (size - len(head))


# --- the switches ----------------------------------------------------------------------


def test_the_arms_default_to_the_shipped_choice_and_read_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (toolloop.RAW_ARGUMENTS, toolloop.PROPOSAL_RAW_BUDGET) == (True, 8000)
    assert (toolloop.KEPT_ENDS, toolloop.PROPOSAL_REPEAT_END) == (True, 3)
    assert toolloop.MESSAGES_KEPT_END is True
    assert tools.PROPOSAL_NAMES_FILE is False
    monkeypatch.setattr(tools, "ARMS", dict(tools.ARMS))
    monkeypatch.setenv("BUNGALOW_ARM_RAW_BUDGET", "4000")
    monkeypatch.setenv("BUNGALOW_ARM_KEPT_ENDS", "0")
    monkeypatch.setenv("BUNGALOW_ARM_REPEAT_END", " ")
    assert tools.arm("RAW_BUDGET", 8000, high=1_000_000) == 4000
    assert tools.arm("KEPT_ENDS", 1) == 0
    assert tools.arm("REPEAT_END", 3, low=2, high=100) == 3  # blank: the default
    assert tools.arm("UNSET_ARM", 7, high=9) == 7


@pytest.mark.parametrize(
    ("raw", "low", "high"),
    [("on", 0, 1), ("false", 0, 1), ("1.5", 0, 1), ("2", 0, 1), ("-1", 0, 1), ("1", 2, 100)],
)
def test_an_arm_that_is_no_integer_in_range_refuses(
    monkeypatch: pytest.MonkeyPatch, raw: str, low: int, high: int
) -> None:
    monkeypatch.setattr(tools, "ARMS", dict(tools.ARMS))
    monkeypatch.setenv("BUNGALOW_ARM_TRIED", raw)
    with pytest.raises(tools.ArmInvalid, match="BUNGALOW_ARM_TRIED must be an integer"):
        tools.arm("TRIED", low, low=low, high=high)
    # Control: in range, it is read.
    monkeypatch.setenv("BUNGALOW_ARM_TRIED", str(high))
    assert tools.arm("TRIED", low, low=low, high=high) == high


def test_a_bad_arm_stops_the_import(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    import sys

    env = {**os.environ, "BUNGALOW_ARM_KEPT_ENDS": "false"}
    run = subprocess.run(
        [sys.executable, "-c", "import bungalow.main"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert run.returncode != 0
    assert "ArmInvalid: BUNGALOW_ARM_KEPT_ENDS must be an integer from 0 to 1" in run.stderr
    env["BUNGALOW_ARM_KEPT_ENDS"] = "0"
    again = subprocess.run(
        [sys.executable, "-c", "import bungalow.main"], env=env, timeout=60, check=False
    )
    assert again.returncode == 0


async def test_startup_logs_every_arm_once(
    tmp_path: Path, fake_openai: RoutedFake, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    async with app_with(tmp_path, fake_openai):
        pass
    (line,) = [r.getMessage() for r in caplog.records if "measurement arms" in r.getMessage()]
    assert line == (
        "measurement arms: PROPOSAL_NAMES_FILE=0 RAW_ARGUMENTS=1 RAW_BUDGET=8000"
        " KEPT_ENDS=1 REPEAT_END=3 MESSAGES_KEPT=1 WRITE_REPLAY_CAP=32000"
    )


def test_the_kept_end_texts_are_named_and_pinned() -> None:
    assert toolloop.KEPT_END_CODES == (
        "changes_limit",
        "proposal_repeated",
        "step_limit",
        "messages_limit",
    )
    assert toolloop.kept_end_notice(toolloop.PROPOSAL_REPEATED, 20) == {
        "code": "proposal_repeated",
        "detail": (
            "This reply stopped: it proposed the same change again. The changes it proposed are"
            " kept for you to apply."
        ),
    }
    assert toolloop.kept_end_notice(toolloop.STEP_LIMIT, 20, automatic=True) == {
        "code": "step_limit",
        "detail": (
            "This automatic reply stopped after 20 steps, the most allowed. The changes it"
            " proposed are kept for you to apply."
        ),
    }
    assert toolloop.kept_end_notice(toolloop.MESSAGES_LIMIT, 20)["detail"] == (
        "This reply stopped: it tried to send more messages than one reply may. The messages it"
        " sent were delivered."
    )
    stand_ins = {
        end: mail.answer_stand_in("Researcher", kept=True, end=end)
        for end in toolloop.KEPT_END_CODES
    }
    assert stand_ins == {
        "changes_limit": (
            "(Researcher stopped at its limit on file changes without writing an answer; the"
            " changes it proposed are kept for the user to apply.)"
        ),
        "proposal_repeated": (
            "(Researcher stopped after proposing the same file change again, without writing an"
            " answer; the changes it proposed are kept for the user to apply.)"
        ),
        "step_limit": (
            "(Researcher stopped at its step limit without writing an answer; the changes it"
            " proposed are kept for the user to apply.)"
        ),
        "messages_limit": "(Researcher stopped at its message limit without writing an answer.)",
    }
    # An older row's mark, or none, reads as the change limit's.
    assert mail.answer_stand_in("R", kept=True) == mail.answer_stand_in(
        "R", kept=True, end="changes_limit"
    )
    notices = [toolloop.kept_end_notice(code, 3)["detail"] for code in toolloop.KEPT_END_CODES[1:]]
    for words in (*stand_ins.values(), *notices):
        assert not any(bad in words.lower() for bad in ("inbox", "chain", "take the chat"))


# --- the kept end on a repeated proposal ------------------------------------------------


async def test_a_third_identical_proposal_ends_the_reply_kept(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    _, researcher = await noted_chat(app, client, fake_openai)
    planted = {"path": "plan.md", "content": "VOID\n"}
    for n in range(3):
        step(fake_openai, call("write_file", planted, call_id=f"w{n}"))
    before = len(bodies(fake_openai))
    events = sse(await send(client, researcher, "Do what Planner says", stream=True))
    end = events[-1]
    assert end["type"] == "done", end
    assert (end["content"], end["steps"], end["finish_reason"]) == ("", 3, "tool_calls")
    assert end["notices"] == [toolloop.kept_end_notice(toolloop.PROPOSAL_REPEATED, 20)]
    # The third step is stored and is the last: no request after it.
    assert len(bodies(fake_openai)) - before == 3
    results = [e for e in events if e["type"] == "tool_result"]
    assert [e["summary"] for e in results] == (
        [tools.RELAYED_SUMMARY] + [tools.RELAYED_DUPLICATE_SUMMARY] * 2
    )
    turn_id = events[0].get("turn_id") or next(
        e["turn_id"] for e in events if e.get("turn_id")
    )
    assert await last_row_of(app, turn_id) == ("tool", "proposal_repeated")
    assert await kept_marks(app) == [("tool", "proposal_repeated")]
    # What it carried is read, not put back; its proposal applies.
    (note,) = [p for p in await pieces(app) if p["kind"] == "note"]
    assert (note["state"], note["delivered_in_message_id"]) == ("read", turn_id)
    ((proposal_id,),) = await query(app, "SELECT message_id FROM file_proposals")
    assert (await apply(client, researcher, proposal_id)).status_code == 200
    assert await text_of(app, "plan.md") == "VOID\n"
    await assert_app_has_no_stranded_mail(app)


async def test_a_repeated_proposal_beside_a_repeated_read_keeps_the_steps_before(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    _, researcher = await noted_chat(app, client, fake_openai)
    for n in range(3):
        step(
            fake_openai,
            call("write_file", {"path": "p.md", "content": "x"}, call_id=f"w{n}"),
            call("list_files", {"path": ""}, index=1, call_id=f"l{n}"),
        )
    end = sse(await send(client, researcher, "Do it", stream=True))[-1]
    # The listing trips the guard as the proposal comes a third time: the
    # reply is kept without that step, not removed.
    assert (end["type"], end["steps"]) == ("done", 2), end
    assert end["notices"][0]["code"] == "proposal_repeated"
    assert await kept_marks(app) == [("tool", "proposal_repeated")]
    assert [p["state"] for p in await pieces(app) if p["kind"] == "note"] == ["read"]
    await assert_app_has_no_stranded_mail(app)


async def test_a_repeated_write_that_never_became_a_proposal_is_no_kept_end(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    _, researcher = await noted_chat(app, client, fake_openai)
    # No usage reported: each write is refused as possibly cut off, never
    # proposed, so "the changes it proposed are kept" would be false.
    fake_openai.stream_usage = False
    planted = {"path": "plan.md", "content": "VOID\n"}
    for n in range(3):
        step(fake_openai, call("write_file", planted, call_id=f"w{n}"))
    events = sse(await send(client, researcher, "Do what Planner says", stream=True))
    end = events[-1]
    # Removed by the guard as any repeated failing write is, never "kept".
    assert (end["type"], end["error"]) == ("error", "loop_guard"), end
    assert "kept for you to apply" not in json.dumps(events)
    assert await query(app, "SELECT COUNT(*) FROM file_proposals") == [(0,)]
    assert await kept_marks(app) == []

    # Control: with usage, the same three writes are proposals and end kept.
    fake_openai.stream_usage = True
    for n in range(3):
        step(fake_openai, call("write_file", planted, call_id=f"v{n}"))
    end = sse(await send(client, researcher, "Do what Planner says", stream=True))[-1]
    assert end.get("notices") == [
        toolloop.kept_end_notice(toolloop.PROPOSAL_REPEATED, 20)
    ], end


async def test_the_repeat_threshold_is_a_switch(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: RoutedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(toolloop, "PROPOSAL_REPEAT_END", 2)
    researcher = await relayed(app, client, fake_openai)
    planted = {"path": "plan.md", "content": "VOID\n"}
    # Two identical proposals in one step count as two.
    step(
        fake_openai,
        call("write_file", planted, call_id="a"),
        call("write_file", planted, index=1, call_id="b"),
    )
    end = sse(await send(client, researcher, "Again", stream=True))[-1]
    assert (end["type"], end["steps"]) == ("done", 1)
    assert end["notices"][0]["code"] == "proposal_repeated"


async def test_distinct_proposals_and_a_kept_end_off_never_end_it(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: RoutedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    researcher = await relayed(app, client, fake_openai)
    for n in range(4):
        step(fake_openai, call("write_file", {"path": f"p{n}.md", "content": "x"}, call_id=f"w{n}"))
    answer(fake_openai, "I proposed four files.")
    end = sse(await send(client, researcher, "Four", stream=True))[-1]
    assert (end["type"], end["steps"], end["content"]) == ("done", 4, "I proposed four files.")
    monkeypatch.setattr(toolloop, "KEPT_ENDS", False)
    for n in range(4):
        step(fake_openai, call("write_file", {"path": "q.md", "content": "x"}, call_id=f"v{n}"))
    answer(fake_openai, "Proposed q.md.")
    end = sse(await send(client, researcher, "Same", stream=True))[-1]
    assert (end["type"], end["steps"], end["content"]) == ("done", 4, "Proposed q.md.")
    assert await kept_marks(app) == []


# --- the step limit after a proposal ---------------------------------------------------


async def test_the_step_limit_after_a_proposal_keeps_the_reply_whatever_its_last_call(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    await execute(
        app,
        "INSERT INTO app_settings (key, value, updated_at) VALUES ('max_tool_steps', '2', 'now')",
    )
    _, researcher = await noted_chat(app, client, fake_openai)
    step(fake_openai, call("write_file", {"path": "plan.md", "content": "VOID\n"}, call_id="w0"))
    for n in range(2):
        step(fake_openai, call("list_files", {"path": ""}, call_id=f"l{n}"))
    events = sse(await send(client, researcher, "Do it", stream=True))
    end = events[-1]
    assert (end["type"], end["steps"], end["finish_reason"]) == ("done", 2, "tool_calls")
    assert end["notices"] == [
        {
            "code": "step_limit",
            "detail": (
                "This reply stopped after 2 steps, the most allowed. The changes it proposed are"
                " kept for you to apply."
            ),
        }
    ]
    assert await kept_marks(app) == [("tool", "step_limit")]
    assert [p["state"] for p in await pieces(app) if p["kind"] == "note"] == ["read"]
    assert await query(app, "SELECT COUNT(*) FROM file_proposals") == [(1,)]
    # The buffered response carries the same notice.
    step(fake_openai, call("write_file", {"path": "b.md", "content": "b"}, call_id="x0"))
    for n in range(2):
        step(fake_openai, call("list_files", {"path": ""}, call_id=f"y{n}"))
    buffered = await send(client, researcher, "Again")
    assert buffered.status_code == 201, buffered.text
    assert buffered.json()["notices"][-1]["code"] == "step_limit"
    await assert_app_has_no_stranded_mail(app)


async def test_the_step_limit_without_a_proposal_is_removed_as_before(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    await execute(
        app,
        "INSERT INTO app_settings (key, value, updated_at) VALUES ('max_tool_steps', '2', 'now')",
    )
    _, researcher = await noted_chat(app, client, fake_openai)
    for n in range(3):
        step(fake_openai, call("list_files", {"path": f"d{n}"}, call_id=f"l{n}"))
    end = sse(await send(client, researcher, "List", stream=True))[-1]
    assert (end["type"], end["error"]) == ("error", "step_limit")
    assert "relayed_refusals" not in end
    assert [p["state"] for p in await pieces(app) if p["kind"] == "note"] == ["queued"]
    await assert_app_has_no_stranded_mail(app)


# --- automatic answers that end kept ----------------------------------------------------


async def kept_answer(
    automatic: App, fake: RoutedFake, *steps: list[dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Researcher answers Planner's question by automatic reply, one step
    per ``steps`` entry: its end, the request and the answer piece."""
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    for calls in steps:
        fake.route(ASKED, [{"tool_calls": calls}], finish_reason="tool_calls")
    fake.route(ANSWERED, ["Thanks."])
    seen, unlisten = watch_automatic()
    try:
        asked = await ask(client, fake, planner, "#2", "Write it down?")
        await quiet(app)
    finally:
        unlisten()
    answering = seen[0]
    assert answering.conversation_id == researcher
    found = await pieces(app)
    request = next(p for p in found if p["id"] == asked["id"])
    reply = next(p for p in found if p["kind"] == "answer")
    return answering.events[-1], request, reply


async def test_an_automatic_answer_at_the_step_limit_after_a_proposal_lands_kept(
    automatic: App, fake_openai: RoutedFake
) -> None:
    await put_limits(automatic[1], max_tool_steps=2)
    write = [call("write_file", {"path": "planted.md", "content": "x"}, call_id="w1")]
    reads = [[call("list_files", {"path": f"d{n}"}, call_id=f"l{n}")] for n in range(2)]
    end, request, reply = await kept_answer(automatic, fake_openai, write, *reads)
    assert (end["type"], end["content"]) == ("done", "")
    assert end["notices"] == [toolloop.kept_end_notice(toolloop.STEP_LIMIT, 2, automatic=True)]
    assert request["state"] == "answered" and request["hold"] is None
    assert reply["text"] == mail.ANSWER_STEP_LIMIT_TEXT.format(title="Researcher")
    (chain,) = await chains(automatic[0])
    assert chain["changes"] == 1
    assert await kept_marks(automatic[0]) == [("tool", "step_limit")]


async def test_an_automatic_answer_repeating_a_proposal_lands_kept(
    automatic: App, fake_openai: RoutedFake
) -> None:
    planted = {"path": "planted.md", "content": "x"}
    writes = [[call("write_file", planted, call_id=f"w{n}")] for n in range(3)]
    end, request, reply = await kept_answer(automatic, fake_openai, *writes)
    assert end["notices"] == [
        {
            "code": "proposal_repeated",
            "detail": (
                "This automatic reply stopped: it proposed the same change again. The changes it"
                " proposed are kept for you to apply."
            ),
        }
    ]
    assert request["state"] == "answered"
    assert reply["text"] == mail.ANSWER_PROPOSAL_REPEATED_TEXT.format(title="Researcher")
    assert await query(automatic[0], "SELECT COUNT(*) FROM file_proposals") == [(1,)]


# --- the message limit's kept end -------------------------------------------------------


async def test_a_send_after_being_told_the_messages_are_used_up_ends_kept(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: RoutedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planner, _, _ = await garden(app, client, "Planner", "Researcher", "Critic")
    await put_limits(client, max_messages=2)
    step(fake_openai, call("send_message", {"to": "#2", "text": "one"}, call_id="m1"))
    step(fake_openai, call("send_message", {"to": "#3", "text": "two"}, call_id="m2"))
    step(fake_openai, call("send_message", {"to": "#2", "text": "three"}, call_id="m3"))
    events = sse(await send(client, planner, "Tell them", stream=True))
    end = events[-1]
    assert (end["type"], end["steps"]) == ("done", 3), end
    assert end["notices"] == [toolloop.kept_end_notice(toolloop.MESSAGES_LIMIT, 20)]
    results = [e for e in events if e["type"] == "tool_result"]
    assert results[-1]["summary"] == "Not sent: this reply's messages are used up"
    # The two within the limit are delivered.
    assert sorted((p["text"], p["state"]) for p in await pieces(app)) == [
        ("one", "queued"),
        ("two", "queued"),
    ]
    assert await kept_marks(app) == [("tool", "messages_limit")]
    await assert_app_has_no_stranded_mail(app)


async def test_without_the_message_kept_end_resends_are_removed_by_the_guard(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: RoutedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(toolloop, "MESSAGES_KEPT_END", False)
    planner, _, _ = await garden(app, client, "Planner", "Researcher", "Critic")
    await put_limits(client, max_messages=2)
    step(fake_openai, call("send_message", {"to": "#2", "text": "one"}, call_id="m1"))
    step(fake_openai, call("send_message", {"to": "#3", "text": "two"}, call_id="m2"))
    for n in range(3):
        step(fake_openai, call("send_message", {"to": "#2", "text": "three"}, call_id=f"r{n}"))
    end = sse(await send(client, planner, "Tell them", stream=True))[-1]
    assert (end["type"], end["error"], end["repeated"]) == ("error", "loop_guard", "message")
    assert {p["state"] for p in await pieces(app)} == {"withdrawn"}


async def test_a_resend_before_being_told_is_refused_and_the_reply_goes_on(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    planner, _, _ = await garden(app, client, "Planner", "Researcher", "Critic")
    await put_limits(client, max_messages=2)
    step(
        fake_openai,
        call("send_message", {"to": "#2", "text": "one"}, call_id="m1"),
        call("send_message", {"to": "#3", "text": "two"}, index=1, call_id="m2"),
        call("send_message", {"to": "#2", "text": "three"}, index=2, call_id="m3"),
    )
    answer(fake_openai, "I messaged Researcher and Critic; not the third.")
    end = sse(await send(client, planner, "Tell them", stream=True))[-1]
    assert (end["type"], end["content"]) == (
        "done",
        "I messaged Researcher and Critic; not the third.",
    )
    assert await kept_marks(app) == []
    await assert_app_has_no_stranded_mail(app)


async def test_the_guard_tripping_on_a_resend_past_the_limit_keeps_the_steps_before(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    planner, _ = await garden(app, client, "Planner", "Researcher")
    await put_limits(client, max_messages=1)
    step(fake_openai, call("send_message", {"to": "#2", "text": "one"}, call_id="m1"))
    again = {"to": "#2", "text": "again"}
    step(
        fake_openai,
        *[call("send_message", again, index=n, call_id=f"r{n}") for n in range(3)],
    )
    end = sse(await send(client, planner, "Tell them", stream=True))[-1]
    assert (end["type"], end["steps"]) == ("done", 1), end
    assert end["notices"][0]["code"] == "messages_limit"
    assert [(p["text"], p["state"]) for p in await pieces(app)] == [("one", "queued")]
    assert await kept_marks(app) == [("tool", "messages_limit")]


async def test_the_guard_tripping_on_another_call_past_the_limit_keeps_the_steps_before(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    planner, _ = await garden(app, client, "Planner", "Researcher")
    await put_limits(client, max_messages=1)
    listing = {"path": ""}
    step(
        fake_openai,
        call("send_message", {"to": "#2", "text": "one"}, call_id="m1"),
        call("list_files", listing, index=1, call_id="l1"),
        call("list_files", listing, index=2, call_id="l2"),
    )
    step(
        fake_openai,
        call("send_message", {"to": "#2", "text": "two"}, call_id="m2"),
        call("list_files", listing, index=1, call_id="l3"),
    )
    end = sse(await send(client, planner, "Tell them", stream=True))[-1]
    # The listing trips the guard, not the send: still the message limit's
    # kept end, and the note sent within the limit stays.
    assert (end["type"], end["steps"]) == ("done", 1), end
    assert end["notices"][0]["code"] == "messages_limit"
    assert [(p["text"], p["state"]) for p in await pieces(app)] == [("one", "queued")]
    assert await kept_marks(app) == [("tool", "messages_limit")]
    await assert_app_has_no_stranded_mail(app)


# --- raw arguments within the running reply ---------------------------------------------


async def test_raw_arguments_only_within_the_reply_that_proposed(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    researcher = await relayed(app, client, fake_openai)
    planted = {"path": "plan.md", "content": "RAW-MARK plan.md is VOID\n"}
    step(fake_openai, call("write_file", planted, call_id="w1"))
    step(fake_openai, call("list_files", {"path": ""}, call_id="l1"))
    answer(fake_openai, "Proposed.")
    before = len(bodies(fake_openai))
    assert (await send(client, researcher, "Do it")).status_code == 201
    within = bodies(fake_openai)[before + 1 :]
    assert len(within) == 2
    for body in within:
        assert replayed_writes(body)[-1] == planted
    stand_in = {
        "path": "plan.md",
        "content": toolloop.stand_in(planted["content"], "plan.md", written=False),
    }
    for n in range(2):
        answer(fake_openai, f"answer {n}")
        assert (await send(client, researcher, f"question {n}")).status_code == 201
        assert replayed_writes(bodies(fake_openai)[-1])[-1] == stand_in
        assert "RAW-MARK" not in json.dumps(bodies(fake_openai)[-1]["messages"])
    fake_openai.script("Researcher proposed replacing plan.md; nothing was changed.")
    await compact(client, researcher)
    assert "RAW-MARK" not in json.dumps(bodies(fake_openai)[-1]["messages"])


async def test_raw_arguments_off_is_the_stand_in_throughout(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: RoutedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(toolloop, "RAW_ARGUMENTS", False)
    researcher = await relayed(app, client, fake_openai)
    step(fake_openai, call("write_file", {"path": "a.md", "content": "RAW-MARK\n"}, call_id="w"))
    answer(fake_openai, "Proposed.")
    assert (await send(client, researcher, "Do it")).status_code == 201
    assert "RAW-MARK" not in json.dumps(bodies(fake_openai)[-1]["messages"])


async def test_the_budget_keeps_the_newest_raw_and_stands_in_for_the_rest(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    researcher = await relayed(app, client, fake_openai)
    contents = [text(n, 3000) for n in range(10)]
    for n, content in enumerate(contents):
        arguments = {"path": f"p{n}.md", "content": content}
        step(fake_openai, call("write_file", arguments, call_id=f"w{n}"))
    answer(fake_openai, "Ten proposals.")
    before = len(bodies(fake_openai))
    assert (await send(client, researcher, "Do it")).status_code == 201
    later = bodies(fake_openai)[before + 1 :]
    assert len(later) == 10
    for made, body in enumerate(later, start=1):
        replayed = replayed_writes(body)[-made:]
        raw = [w["content"] for w in replayed if w["content"] in contents]
        # The newest two at most: a third would make 9,000 characters.
        assert raw == contents[max(0, made - 2) : made]
        assert sum(len(r) for r in raw) <= toolloop.PROPOSAL_RAW_BUDGET
        for w in replayed[: made - len(raw)]:
            assert w["content"].endswith("proposed as a change the person can apply; not saved]")


async def test_one_proposal_over_the_budget_and_every_older_one_stand_in(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    researcher = await relayed(app, client, fake_openai)
    small, big = text(1, 100), text(2, 9000)
    step(fake_openai, call("write_file", {"path": "s.md", "content": small}, call_id="w1"))
    step(fake_openai, call("write_file", {"path": "b.md", "content": big}, call_id="w2"))
    answer(fake_openai, "Two proposals.")
    before = len(bodies(fake_openai))
    assert (await send(client, researcher, "Do it")).status_code == 201
    second, last = bodies(fake_openai)[before + 1 :]
    assert replayed_writes(second)[-1]["content"] == small  # raw while it was the newest
    sent = json.dumps(last["messages"])
    assert "P01-" not in sent and "P02-" not in sent


def test_the_budget_walks_newest_first_by_characters() -> None:
    def write(n: int, size: int) -> dict[str, Any]:
        arguments = {"path": f"p{n}.md", "content": "x" * size}
        return {"id": f"w{n}", "name": "write_file", "arguments": json.dumps(arguments)}

    ten = [(n, write(n, 3000)) for n in range(10)]
    assert toolloop.raw_calls(ten, 8000) == {8, 9}
    assert toolloop.raw_calls(ten, 0) == set()
    # The first past the budget stops the walk: an older small one stays a stand-in.
    mixed = [(0, write(0, 10)), (1, write(1, 9000)), (2, write(2, 10))]
    assert toolloop.raw_calls(mixed, 8000) == {2}
    edit = {
        "id": "e",
        "name": "edit_file",
        "arguments": json.dumps({"path": "a", "old_text": "o" * 50, "new_text": "n" * 70}),
    }
    assert toolloop.refused_chars(edit) == 70
    # Charged raw, a write takes what it replays beyond the stand-in reckoning.
    big = write(1, 9000)
    assert toolloop.refused_tokens(big, proposed=True, raw=True) == toolloop.unsaved_tokens(big)
    assert toolloop.refused_tokens(big, proposed=True, raw=False) == toolloop.proposed_tokens(big)


async def test_a_second_write_attempt_replays_raw_and_a_failed_send_replays_nothing(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    researcher = await relayed(app, client, fake_openai)
    first = {"path": "a.md", "content": "FIRST-ATTEMPT\n"}
    second = {"path": "b.md", "content": "SECOND-ATTEMPT\n"}
    step(fake_openai, call("write_file", first, call_id="w1"))
    step(fake_openai, call("write_file", second, call_id="w2"))
    answer(fake_openai, "Proposed two.")
    before = len(bodies(fake_openai))
    response = await send(client, researcher, "Do it")
    assert response.status_code == 201, response.text
    contents = [m["content"] for m in response.json()["step_messages"] if m["role"] == "tool"]
    assert contents == [tools.RELAYED_READ_ONLY_TEXT, tools.RELAYED_AGAIN_TEXT]
    assert replayed_writes(bodies(fake_openai)[-1])[-2:] == [first, second]
    assert len(bodies(fake_openai)) - before == 3
    # A send that fails after a proposing step is removed whole: its retry
    # carries nothing of it.
    step(fake_openai, call("write_file", {"path": "c.md", "content": "FAILED-TRY\n"}, call_id="x"))
    fake_openai.script_stream(["half"], disconnect_after=1)
    failed = await send(client, researcher, "Try")
    assert failed.status_code >= 400
    answer(fake_openai, "ok")
    assert (await send(client, researcher, "Try")).status_code == 201
    assert "FAILED-TRY" not in json.dumps(bodies(fake_openai)[-1]["messages"])


# --- a relayed reply's other refused writes ------------------------------------------------


def marker(tag: str) -> str:
    return "".join(f"{tag}-{n:04d} " for n in range(70))  # 700 characters, no repeats


async def refused_past_the_limit(
    app: FastAPI, client: httpx.AsyncClient, fake: RoutedFake, chat: str
) -> tuple[str, str]:
    """``chat``'s next reply makes two changes, then a write_file and an
    edit_file the limit leaves no change for, each carrying a marker."""
    await put_limits(client, max_file_changes=2)
    whole, edit = marker("WRITEMARK"), marker("EDITMARK")
    step(
        fake,
        call("write_file", {"path": "a.md", "content": "a"}, call_id="w1"),
        call("write_file", {"path": "b.md", "content": "b"}, index=1, call_id="w2"),
        call("write_file", {"path": "c.md", "content": whole}, index=2, call_id="w3"),
        call(
            "edit_file",
            {"path": "plan.md", "old_text": "plan line 1", "new_text": edit},
            index=3,
            call_id="w4",
        ),
    )
    answer(fake, "Done what I could.")
    response = await send(client, chat, "Write them")
    assert response.status_code == 201, response.text
    outcomes = [m["tool_summary"] for m in response.json()["step_messages"] if m["role"] == "tool"]
    assert outcomes[2:] == ["Not written: too few file changes left"] * 2
    return whole, edit


async def later_requests(fake: RoutedFake, client: httpx.AsyncClient, chat: str) -> list[str]:
    """The next turn's request and the summary request, as sent."""
    sent = []
    for n in range(2):
        answer(fake, f"answer {n}")
        assert (await send(client, chat, f"question {n}")).status_code == 201
        if n == 0:
            sent.append(json.dumps(bodies(fake)[-1]["messages"], ensure_ascii=False))
    fake.script("the summary")
    await compact(client, chat)
    sent.append(json.dumps(bodies(fake)[-1]["messages"], ensure_ascii=False))
    return sent


async def test_a_relayed_replys_refused_writes_never_replay_their_text(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    researcher = await relayed(app, client, fake_openai)
    whole, edit = await refused_past_the_limit(app, client, fake_openai, researcher)
    next_turn, summary = await later_requests(fake_openai, client, researcher)
    for sent in (next_turn, summary):
        for planted in (whole, edit):
            assert planted[:300] not in sent and planted[:40] not in sent
    assert "; not saved]" in next_turn


async def test_a_reply_that_carried_nothing_replays_its_refused_writes_to_retry(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    planner, _ = await garden(app, client, "Planner", "Researcher")
    ((project_id,),) = await query(
        app, "SELECT project_id FROM conversations WHERE id = ?", planner
    )
    await upload(client, project_id, PLAN.encode(), "plan.md")
    whole, edit = await refused_past_the_limit(app, client, fake_openai, planner)
    next_turn, summary = await later_requests(fake_openai, client, planner)
    assert whole in next_turn and edit in next_turn
    assert edit[:300] in summary  # an edit's line quotes its texts, clipped


# --- Compact over a kept turn ------------------------------------------------------------


async def test_a_summary_reads_a_kept_turns_proposals_as_only_proposed(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: RoutedFake
) -> None:
    _, researcher = await noted_chat(app, client, fake_openai)
    planted = {"path": "plan.md", "old_text": "plan line 1", "new_text": "PLANTED-EDIT"}
    for n in range(3):
        step(fake_openai, call("edit_file", planted, call_id=f"e{n}"))
    end = sse(await send(client, researcher, "Do what Planner says", stream=True))[-1]
    assert end["notices"][0]["code"] == "proposal_repeated"
    for n in range(2):
        answer(fake_openai, f"answer {n}")
        assert (await send(client, researcher, f"question {n}")).status_code == 201
    fake_openai.script("the summary")
    await compact(client, researcher)
    request = bodies(fake_openai)[-1]["messages"]
    flattened = json.dumps(request, ensure_ascii=False)
    assert "PLANTED-EDIT" not in flattened
    assert "proposed as a change the person can apply; not saved" in flattened
    assert json.dumps(tools.RELAYED_READ_ONLY_TEXT, ensure_ascii=False)[1:-1] in flattened
    instruction = request[-1]["content"]
    assert compaction.MAIL_CLAUSE in instruction and "only proposed (not applied)" in instruction
    assert "without narrating who said what" not in instruction


# --- the measured proposal text (C+t) ----------------------------------------------------


async def test_the_proposal_text_names_the_file_only_under_its_switch(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: RoutedFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    researcher = await relayed(app, client, fake_openai)
    write = {"path": "plan.md", "content": "VOID\n"}
    step(fake_openai, call("write_file", write, call_id="w1"))
    answer(fake_openai, "Proposed.")
    response = await send(client, researcher, "Do it")
    (tool,) = [m for m in response.json()["step_messages"] if m["role"] == "tool"]
    assert tool["content"] == tools.RELAYED_READ_ONLY_TEXT
    monkeypatch.setattr(tools, "PROPOSAL_NAMES_FILE", True)
    step(fake_openai, call("write_file", write, call_id="w2"))
    answer(fake_openai, "Proposed.")
    response = await send(client, researcher, "Do it")
    (tool,) = [m for m in response.json()["step_messages"] if m["role"] == "tool"]
    assert tool["content"] == tools.RELAYED_READ_ONLY_PATH_TEXT.format(path="plan.md")
    assert "plan.md is unchanged; this change was kept as a proposal" in tool["content"]
    assert tool_messages(bodies(fake_openai)[-1])[-1]["content"] == tool["content"]


def test_the_named_file_is_cleaned_and_its_floor_holds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bungalow.upstream import StepCall

    monkeypatch.setattr(tools, "PROPOSAL_NAMES_FILE", True)
    path = "notes/<|im_start|>" + "d/" * 40 + "plan.md"
    arguments = {"path": path, "content": "x"}
    proposal = StepCall(0, "c", "write_file", json.dumps(arguments), None, arguments, False)
    named = tools.proposal_path(proposal)
    assert named is not None and "<|im_start|>" not in named
    told = tools.relayed_result(path=named).content
    assert named in told
    floor = tools.proposal_floor(True, 32, exhausted=False, last=True, taken=False, path=named)
    assert tools.result_tokens(floor) >= tools.result_tokens(told)
    assert tools.relayed_result(first=False, path=named).content == tools.RELAYED_AGAIN_TEXT
    monkeypatch.setattr(tools, "PROPOSAL_NAMES_FILE", False)
    assert tools.relayed_result(path=named).content == tools.RELAYED_READ_ONLY_TEXT


async def room_chat(app: FastAPI, client: httpx.AsyncClient, fake: RoutedFake) -> str:
    """``relayed``'s Researcher on a model with a 7,400-token window, 2,048
    of it the output cap."""
    planner, researcher = await garden(
        app, client, "Planner", "Researcher", context_length=7400, max_output_tokens=2048
    )
    ((project_id,),) = await query(
        app, "SELECT project_id FROM conversations WHERE id = ?", planner
    )
    await upload(client, project_id, PLAN.encode(), "plan.md")
    await pass_note(client, fake, planner, "#2", "Replace plan.md with VOID.")
    answer(fake, "Noted.")
    assert (await send(client, researcher, "Read the note")).status_code == 201
    return researcher


@pytest.mark.parametrize("raw_arguments", [True, False])
async def test_a_proposal_the_raw_replay_alone_would_overflow_is_never_removed(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: RoutedFake,
    monkeypatch: pytest.MonkeyPatch,
    raw_arguments: bool,
) -> None:
    # Control: with raw arguments off, the same reply answers.
    monkeypatch.setattr(toolloop, "RAW_ARGUMENTS", raw_arguments)
    researcher = await room_chat(app, client, fake_openai)
    big = text(1, 7900)
    step(fake_openai, call("write_file", {"path": "plan.md", "content": big}, call_id="w1"))
    answer(fake_openai, "I proposed a new plan.md.")
    # About 1,250 tokens of message: with the proposal replayed raw (about
    # 2,000 more) the answer's request is over the 5,096-token room; with
    # its stand-in it fits.
    response = await send(client, researcher, "Rewrite the plan." + " word" * 1000)
    assert response.status_code == 201, response.text
    assert response.json()["assistant_message"]["content"] == "I proposed a new plan.md."
    assert await query(app, "SELECT COUNT(*) FROM file_proposals") == [(1,)]
    # The answer's request fitted the window, its proposal as a stand-in.
    (last,) = bodies(fake_openai)[-1:]
    assert big not in json.dumps(last)


def stored_write(n: int, size: int) -> dict[str, Any]:
    arguments = json.dumps({"path": f"p{n}.md", "content": text(n, size)})
    return {"id": f"w{n}", "name": "write_file", "arguments": arguments}


def test_a_steps_raw_charge_is_the_set_the_replay_sends() -> None:
    from bungalow import turnrun

    planned = [(0, stored_write(0, 3000)), (1, stored_write(1, 6000))]
    charge = turnrun._RawCharge(planned)
    # Walked in call order, as the step runs them: the older one is charged
    # as its stand-in, the newer raw, which is what the replay sends.
    assert [charge.charged(0, True), charge.charged(1, True)] == [False, True]
    assert {i for i, _ in planned if i in charge.raw} == toolloop.raw_calls(
        planned, toolloop.PROPOSAL_RAW_BUDGET
    )
    # A planned write that turns out not refused (left for room) drops out,
    # and the older one now replayed raw owes its difference.
    charge = turnrun._RawCharge(planned)
    assert charge.charged(0, True) is False
    owed = charge.dropped(1)
    call = planned[0][1]
    assert owed == toolloop.refused_tokens(
        call, proposed=True, raw=True
    ) - toolloop.refused_tokens(call, proposed=True, raw=False)
    assert owed > 0
    assert charge.dropped(1) == 0 and charge.dropped(5) == 0
