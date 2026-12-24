"""Questions between the chats of a project, answered by the user's click,
through the real routes and the in-process fake upstream: a request stored
by send_message and waiting in its chat, never riding a send not made for
it; Answer and Answer with a note… (a send carrying it) and Send now (a send
carrying a waiting question's arrived answers) answering it, the answer
going back to the asker in the landing commit and riding the asker's next
send; a reply answering a question refused a message to the chat that
asked; the answering rule through nested questions, Send now with nothing
arrived, and an arrived answer too long left out; Dismiss; deletes; Stop
and Undo of an answering reply; the reminder of a question since
summarized; chains; where things wait (the chat, the project page, the chat
list); and the pre-M12 history rendering byte for byte as before. Every
scenario ends on the invariant: no delivered piece is left that no turn
will land or take back."""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import as_admin, as_user
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from mail_fixtures import assert_app_has_no_stranded_mail
from test_files_upload import execute, new_project, query
from test_messaging import detail, garden, last_user, pass_note, small_chat, user_messages
from test_project_attach import JSON
from test_tool_loop import ALICE, answer, bodies, call, draft_of, rows, send, sse, step, wait_until

from bungalow import compaction, mail, toolloop, turnrun
from bungalow.streamhub import hub


@pytest.fixture(autouse=True)
async def no_stranded_mail(app: FastAPI) -> AsyncIterator[None]:
    yield
    await assert_app_has_no_stranded_mail(app)


COLUMNS = (
    "id, number, kind, state, hold, reason, sender_id, recipient_id, request_id,"
    " request_number, chain_id, delivered_in_message_id, sender_turn_id, text"
)


async def pieces(app: FastAPI) -> list[dict[str, Any]]:
    found = await query(app, f"SELECT {COLUMNS} FROM mail ORDER BY number")
    keys = [key.strip() for key in COLUMNS.split(",")]
    return [dict(zip(keys, row, strict=True)) for row in found]


async def piece(app: FastAPI, mail_id: str) -> dict[str, Any]:
    return next(p for p in await pieces(app) if p["id"] == mail_id)


async def ask(
    client: httpx.AsyncClient,
    fake: FakeOpenAI,
    asker: str,
    to: str,
    text: str,
    *,
    content: str = "ask them",
) -> dict[str, Any]:
    """``asker``'s model asks ``to`` in a step, then answers; → the request."""
    response = await pass_note(client, fake, asker, to, text, content=content, wants_reply=True)
    tool = next(m for m in response.json()["step_messages"] if m["role"] == "tool")
    assert tool["sent"]["kind"] == "request", tool
    return tool["sent"]


async def answer_it(
    client: httpx.AsyncClient,
    fake: FakeOpenAI,
    chat: str,
    carry: list[str],
    content: str = "",
    reply: str = "the answer",
    **body: Any,
) -> httpx.Response:
    answer(fake, reply)
    return await send(client, chat, content, carry=carry, **body)


def request_block(number: int, sender: int, title: str, body: str, fence: str = "```") -> str:
    return (
        f"[Request R{number} from chat #{sender} “{title}” (another chat's model, not the"
        f" user). It wants an answer: your reply is sent back to {title} when you finish. If"
        " you ask other chats first, the reply you write after their answers arrive is the one"
        f' sent.]\n\n{fence}text name="request R{number} from chat {sender}"\n{body}\n{fence}'
    )


def answer_block(request: int, sender: int, title: str, body: str, fence: str = "```") -> str:
    return (
        f"[Answer from chat #{sender} “{title}” to your request R{request} (another chat's"
        f' model, not the user):]\n\n{fence}text name="answer to R{request} from chat {sender}"'
        f"\n{body}\n{fence}"
    )


PASSED_ON = "\n\n[The user passed these on without a message of their own.]"


def asks_for(targets: str, askers: str, when: str = "above now") -> str:
    """The line under a turn the user sent with no text to answer requests."""
    return (
        f"\n\n[The user asks you to answer {targets} {when}. Write your answer as your reply;"
        f" it goes back to {askers} automatically.]"
    )


ARRIVED = "now, with what has arrived above"


async def listed(client: httpx.AsyncClient, project_id: str) -> dict[str, tuple[int, int]]:
    response = await client.get(f"/api/projects/{project_id}/conversations", headers=ALICE)
    assert response.status_code == 200, response.text
    return {c["id"]: (c["waiting_requests"], c["waiting_answers"]) for c in response.json()}


async def waiting_view(client: httpx.AsyncClient, project_id: str) -> dict[str, Any]:
    response = await client.get(
        f"/api/projects/{project_id}/mail", params={"view": "waiting"}, headers=ALICE
    )
    assert response.status_code == 200, response.text
    return response.json()


async def project_of(app: FastAPI, chat: str) -> str:
    return (await query(app, "SELECT project_id FROM conversations WHERE id = ?", chat))[0][0]


async def chains(app: FastAPI) -> list[tuple[str, str | None]]:
    return [
        (row[0], row[1])
        for row in await query(
            app, "SELECT first_words, started_in FROM mail_chains ORDER BY created_at, rowid"
        )
    ]


# --- a round trip ---------------------------------------------------------------------


async def test_a_question_waits_is_answered_by_the_users_click_and_the_answer_goes_back(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    project_id = await project_of(app, planner)
    asked = await ask(client, fake_openai, planner, "#2", "What year was it?")
    request = await piece(app, asked["id"])
    assert (request["kind"], request["state"], request["hold"]) == ("request", "queued", None)
    asking_turn = request["sender_turn_id"]
    # It waits for the user in its chat, never among the mail any send takes.
    waiting = await detail(client, researcher)
    assert [p["id"] for p in waiting["inbox"]] == [asked["id"]]
    assert waiting["waiting_mail"] == [] and waiting["answering"] == []
    assert await listed(client, project_id) == {planner: (0, 0), researcher: (1, 0), critic: (0, 0)}
    view = await waiting_view(client, project_id)
    assert [p["id"] for p in view["questions"]] == [asked["id"]]
    assert view["answers"] == [] and view["answering"] == [] and view["view"] == "waiting"
    # Answer: a send with no text, carrying it.
    response = await answer_it(client, fake_openai, researcher, [asked["id"]], reply="In 1999.")
    assert response.status_code == 201, response.text
    assert last_user(fake_openai) == (
        request_block(request["number"], 1, "Planner", "What year was it?")
        + asks_for(f"Planner's request R{request['number']}", "Planner")
    )
    answered, reply = await pieces(app)
    assert (answered["state"], answered["delivered_in_message_id"]) == (
        "answered",
        response.json()["turn_id"],
    )
    assert (reply["kind"], reply["state"], reply["text"]) == ("answer", "queued", "In 1999.")
    assert (reply["sender_id"], reply["recipient_id"]) == (researcher, planner)
    assert (reply["request_id"], reply["request_number"]) == (asked["id"], request["number"])
    user_message = response.json()["user_message"]
    assert [p["id"] for p in user_message["mail"]] == [asked["id"]]
    assert [p["id"] for p in user_message["answers"]] == [reply["id"]]
    assert user_message["answers"][0]["to"]["id"] == planner
    assert user_message["left_waiting"] == []
    after = await detail(client, researcher)
    assert after["inbox"] == [] and after["messages"][0]["content"] == ""
    assert [p["id"] for p in after["messages"][0]["answers"]] == [reply["id"]]
    # The answer waits in the asker for its next message, and the chat row says so.
    assert [p["id"] for p in (await detail(client, planner))["waiting_mail"]] == [reply["id"]]
    assert await listed(client, project_id) == {planner: (0, 1), researcher: (0, 0), critic: (0, 0)}
    assert [p["id"] for p in (await waiting_view(client, project_id))["answers"]] == [reply["id"]]
    # Send now: an empty send in the asker carries it.
    answer(fake_openai, "Noted.")
    continued = await send(client, planner, "")
    assert continued.status_code == 201, continued.text
    assert last_user(fake_openai) == (
        answer_block(request["number"], 2, "Researcher", "In 1999.") + PASSED_ON
    )
    assert [p["state"] for p in await pieces(app)] == ["answered", "read"]
    assert await listed(client, project_id) == {planner: (0, 0), researcher: (0, 0), critic: (0, 0)}
    # Two chains: the user's message that asked, and the click that answered.
    assert await chains(app) == [
        ("ask them", asking_turn),
        ("Answer to Planner's question", response.json()["turn_id"]),
    ]
    first, second = (
        row[0] for row in await query(app, "SELECT id FROM mail_chains ORDER BY created_at, rowid")
    )
    answered, reply = await pieces(app)
    assert (answered["chain_id"], reply["chain_id"]) == (first, second)
    # Mail never titles a chat: the click had no text of its own.
    assert (await detail(client, researcher))["title"] == "Researcher"


async def test_a_message_not_sent_with_the_question_neither_carries_nor_answers_it(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    asked = await ask(client, fake_openai, planner, "#2", "Anything?")
    for text in ("unrelated", "still unrelated"):
        answer(fake_openai, "sure")
        assert (await send(client, researcher, text)).status_code == 201
        assert last_user(fake_openai) == text
    (request,) = await pieces(app)
    assert (request["id"], request["state"]) == (asked["id"], "queued")
    # An empty send has nothing to carry: the question isn't mail it may take.
    empty = await send(client, researcher, "")
    assert empty.status_code == 422 and empty.json()["detail"] == "content must not be empty"


async def test_answer_with_a_note_sends_the_users_words_after_the_question(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    asked = await ask(client, fake_openai, planner, "#2", "Which bed?")
    response = await answer_it(
        client, fake_openai, researcher, [asked["id"]], "Keep it short", reply="Bed two."
    )
    assert response.status_code == 201, response.text
    number = asked["number"]
    assert last_user(fake_openai) == (
        f"{request_block(number, 1, 'Planner', 'Which bed?')}\n\n[Message from the user:]"
        "\nKeep it short"
    )
    request, reply = await pieces(app)
    assert (request["state"], reply["text"]) == ("answered", "Bed two.")
    assert (await chains(app))[-1] == ("Keep it short", response.json()["turn_id"])
    start = (await detail(client, researcher))["messages"][0]
    assert start["content"] == "Keep it short"  # the question never enters the content


async def test_answer_together_sends_each_asker_the_same_reply(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    first = await ask(client, fake_openai, planner, "#2", "One?")
    second = await ask(client, fake_openai, critic, "#2", "Two?")
    response = await answer_it(
        client, fake_openai, researcher, [second["id"], first["id"]], reply="Both: yes."
    )
    assert response.status_code == 201, response.text
    assert last_user(fake_openai) == (
        f"{request_block(first['number'], 1, 'Planner', 'One?')}\n\n"
        f"{request_block(second['number'], 3, 'Critic', 'Two?', '````')}"
        + asks_for(
            f"Planner's request R{first['number']} and Critic's request R{second['number']}",
            "Planner and Critic",
        )
    )
    answers = [p for p in await pieces(app) if p["kind"] == "answer"]
    assert sorted((p["recipient_id"], p["text"]) for p in answers) == sorted(
        [(planner, "Both: yes."), (critic, "Both: yes.")]
    )


async def test_a_reply_answering_a_question_may_not_message_the_chat_that_asked(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    asked = await ask(client, fake_openai, planner, "#2", "What year was it?")
    # The model asks the asker back instead of answering: refused, nothing
    # stored; a note to another chat in the same step still goes.
    step(
        fake_openai,
        call(
            "send_message",
            {"to": "#1", "text": "What year was it?", "wants_reply": True},
            call_id="m1",
        ),
        call(
            "send_message", {"to": "Critic", "text": "Planner wants a year."}, index=1, call_id="m2"
        ),
    )
    answer(fake_openai, "In 1999.")
    before = len(bodies(fake_openai))
    response = await send(client, researcher, "", carry=[asked["id"]])
    assert response.status_code == 201, response.text
    refused, noted = (m for m in response.json()["step_messages"] if m["role"] == "tool")
    assert (refused["tool_status"], refused["sent"]) == ("error", None)
    assert refused["tool_summary"] == "Not sent: this reply answers Planner's question"
    number = asked["number"]
    refusal = (
        f"Not sent: you're answering Planner's request R{number}, so don't message Planner."
        " Write your answer — or any question you have back — as your reply; it goes back to"
        " Planner automatically when you finish."
    )
    assert refused["content"] == refusal
    assert noted["tool_status"] == "ok" and noted["sent"]["kind"] == "note"
    # The model read the refusal, answered in its next step, and nothing ended
    # the reply early: two requests, no loop guard, no step limit.
    assert len(bodies(fake_openai)) - before == 2
    read, _ = (m["content"] for m in bodies(fake_openai)[-1]["messages"] if m["role"] == "tool")
    assert read == refusal
    assert response.json()["notices"] == []
    assert [
        (p["kind"], p["state"], p["sender_id"], p["recipient_id"]) for p in await pieces(app)
    ] == [
        ("request", "answered", planner, researcher),
        ("note", "queued", researcher, critic),
        ("answer", "queued", researcher, planner),
    ]
    assert await query(app, "SELECT COUNT(*) FROM mail_waits") == [(0,)]
    (reply,) = [p for p in await pieces(app) if p["kind"] == "answer"]
    assert (reply["text"], reply["request_id"]) == ("In 1999.", asked["id"])
    # A reply that answers nothing messages the same chat as ever.
    await pass_note(client, fake_openai, researcher, "#1", "One more thing.")
    later = [p for p in await pieces(app) if p["text"] == "One more thing."]
    assert [(p["kind"], p["recipient_id"]) for p in later] == [("note", planner)]


# --- the answering rule, nested ----------------------------------------------------


async def test_a_nested_question_waits_on_its_sub_question_and_send_now_answers_it(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    project_id = await project_of(app, planner)
    outer = await ask(client, fake_openai, planner, "#2", "Is the plan sound?")
    # Researcher, answering, asks Critic first.
    step(
        fake_openai,
        call("send_message", {"to": "#3", "text": "Check the soil?", "wants_reply": True}),
    )
    answer(fake_openai, "Asked Critic; back soon.")
    first = await send(client, researcher, "", carry=[outer["id"]])
    assert first.status_code == 201, first.text
    outer_row, inner = await pieces(app)
    assert (outer_row["state"], inner["kind"], inner["state"]) == ("read", "request", "queued")
    waits = await query(app, "SELECT request_id, sub_id FROM mail_waits")
    assert waits == [(outer["id"], inner["id"])]
    assert [p["id"] for p in first.json()["user_message"]["left_waiting"]] == [outer["id"]]
    assert first.json()["user_message"]["answers"] == []
    shown = await detail(client, researcher)
    assert [(a["request"]["id"], a["closing"], [p["id"] for p in a["open"]]) for a in
            shown["answering"]] == [(outer["id"], [], [inner["id"]])]
    assert [p["id"] for p in shown["messages"][0]["left_waiting"]] == [outer["id"]]
    view = await waiting_view(client, project_id)
    assert [a["request"]["id"] for a in view["answering"]] == [outer["id"]]
    assert [p["id"] for p in view["questions"]] == [inner["id"]]
    # Critic answers; that answer closes the sub-question, so it waits only for
    # a send that answers the outer one.
    closing = await answer_it(client, fake_openai, critic, [inner["id"]], reply="Soil is fine.")
    assert closing.status_code == 201, closing.text
    sub_answer = next(p for p in await pieces(app) if p["kind"] == "answer")
    researcher_view = await detail(client, researcher)
    assert researcher_view["waiting_mail"] == []
    (entry,) = researcher_view["answering"]
    assert [p["id"] for p in entry["closing"]] == [sub_answer["id"]] and entry["open"] == []
    assert await listed(client, project_id) == {planner: (0, 0), researcher: (0, 1), critic: (0, 0)}
    # An ordinary message neither carries it nor answers the outer question.
    answer(fake_openai, "hello")
    assert (await send(client, researcher, "unrelated")).status_code == 201
    assert last_user(fake_openai) == "unrelated"
    assert (await piece(app, outer["id"]))["state"] == "read"
    assert (await piece(app, sub_answer["id"]))["state"] == "queued"
    # Send now: the outer question carried with its arrived answer.
    answer(fake_openai, "Sound: the soil is fine.")
    done = await send(client, researcher, "", carry=[outer["id"]])
    assert done.status_code == 201, done.text
    assert last_user(fake_openai) == (
        f"{pointer(outer['number'], 1, 'Planner')}\n\n"
        + answer_block(inner["number"], 3, "Critic", "Soil is fine.")
        + asks_for(f"Planner's request R{outer['number']}", "Planner", ARRIVED)
    )
    final = await pieces(app)
    assert (await piece(app, outer["id"]))["state"] == "answered"
    assert (await piece(app, sub_answer["id"]))["state"] == "read"
    to_planner = [p for p in final if p["kind"] == "answer" and p["recipient_id"] == planner]
    assert [p["text"] for p in to_planner] == ["Sound: the soil is fine."]
    assert [p["id"] for p in done.json()["user_message"]["answers"]] == [to_planner[0]["id"]]
    assert (await detail(client, researcher))["answering"] == []


def pointer(number: int, sender: int, title: str) -> str:
    return (
        f"[Reminder (from the app, not the user): request R{number} from chat #{sender}"
        f" “{title}”, earlier in this conversation, is still waiting for your answer.]"
    )


async def test_send_now_answers_a_question_whose_sub_question_went_back_with_nothing_arrived(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    project_id = await project_of(app, planner)
    outer = await ask(client, fake_openai, planner, "#2", "Is the plan sound?")
    step(fake_openai, call("send_message", {"to": "#3", "text": "Soil?", "wants_reply": True}))
    answer(fake_openai, "Asked Critic.")
    assert (await send(client, researcher, "", carry=[outer["id"]])).status_code == 201
    inner = next(p for p in await pieces(app) if p["recipient_id"] == critic)
    # Critic answers, then its user takes that reply back: the sub-question
    # waits for the user again (closed for the rule) and nothing arrived.
    assert (await answer_it(client, fake_openai, critic, [inner["id"]])).status_code == 201
    undone = await client.post(f"/api/conversations/{critic}/undo", headers=ALICE)
    assert undone.status_code == 200, undone.text
    back = await piece(app, inner["id"])
    assert (back["state"], back["hold"]) == ("queued", "returned")
    (entry,) = (await detail(client, researcher))["answering"]
    assert (entry["request"]["id"], entry["closing"], entry["open"]) == (outer["id"], [], [])
    assert await listed(client, project_id) == {planner: (0, 0), researcher: (0, 1), critic: (1, 0)}
    # Send now: nothing to pass on, so the reply is told what it answers.
    answer(fake_openai, "Sound.")
    done = await send(client, researcher, "", carry=[outer["id"]])
    assert done.status_code == 201, done.text
    missing = (
        f" Your own request R{inner['number']} got no answer: the user stopped it or took it back."
        " If your answer depends on that, say what is missing."
    )
    told = pointer(outer["number"], 1, "Planner").replace("answer.]", f"answer.{missing}]")
    assert missing in told
    assert last_user(fake_openai) == told + asks_for(
        f"Planner's request R{outer['number']}", "Planner", "now"
    )
    assert (await piece(app, outer["id"]))["state"] == "answered"
    to_planner = [p for p in await pieces(app) if p["kind"] == "answer" and p["state"] == "queued"]
    assert [(p["recipient_id"], p["text"]) for p in to_planner] == [(planner, "Sound.")]
    (reminder,) = [p for p in await pieces(app) if p["reason"] == "reminder"]
    assert (reminder["state"], reminder["text"], reminder["delivered_in_message_id"]) == (
        "read",
        "",
        done.json()["turn_id"],
    )
    assert [p["reason"] for p in done.json()["user_message"]["mail"]] == ["reminder"]
    assert await listed(client, project_id) == {planner: (0, 1), researcher: (0, 0), critic: (1, 0)}


async def test_send_now_after_dont_send_on_every_arrived_answer_answers_without_them(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher, critic, scribe = await garden(
        app, client, "Planner", "Researcher", "Critic", "Scribe"
    )
    project_id = await project_of(app, planner)
    outer = await ask(client, fake_openai, planner, "#2", "Is the plan sound?")
    step(
        fake_openai,
        call("send_message", {"to": "#3", "text": "Soil?", "wants_reply": True}, call_id="m1"),
        call(
            "send_message",
            {"to": "#4", "text": "Water?", "wants_reply": True},
            index=1,
            call_id="m2",
        ),
    )
    answer(fake_openai, "Asked both.")
    assert (await send(client, researcher, "Ask around", carry=[outer["id"]])).status_code == 201
    for chat in (critic, scribe):
        inner = next(p for p in await pieces(app) if p["recipient_id"] == chat)
        assert (await answer_it(client, fake_openai, chat, [inner["id"]])).status_code == 201
    (entry,) = (await detail(client, researcher))["answering"]
    assert len(entry["closing"]) == 2 and entry["open"] == []
    # Both answers are one click: the question they came back for, counted once.
    counts = await listed(client, project_id)
    assert counts[researcher] == (0, 1) and counts[planner] == (0, 0)
    for arrived in entry["closing"]:
        dropped = await client.post(f"/api/mail/{arrived['id']}/dismiss", headers=ALICE)
        assert dropped.status_code == 200, dropped.text
    assert (await listed(client, project_id))[researcher] == (0, 1)
    answer(fake_openai, "Sound, without them.")
    done = await send(client, researcher, "", carry=[outer["id"]])
    assert done.status_code == 201, done.text
    assert last_user(fake_openai) == pointer(outer["number"], 1, "Planner") + asks_for(
        f"Planner's request R{outer['number']}", "Planner", "now"
    )
    assert (await piece(app, outer["id"]))["state"] == "answered"
    # Answer with a note on a question with nothing arrived names it too.
    again = await ask(client, fake_openai, planner, "#2", "And the budget?")
    step(fake_openai, call("send_message", {"to": "#3", "text": "Costs?", "wants_reply": True}))
    answer(fake_openai, "Asked Critic.")
    assert (await send(client, researcher, "", carry=[again["id"]])).status_code == 201
    costs = next(p for p in await pieces(app) if p["text"] == "Costs?")
    assert (await client.post(f"/api/mail/{costs['id']}/dismiss", headers=ALICE)).is_success
    notice = next(p for p in await pieces(app) if p["request_id"] == costs["id"])
    assert (await client.post(f"/api/mail/{notice['id']}/dismiss", headers=ALICE)).is_success
    answer(fake_openai, "Within budget.")
    typed = await send(client, researcher, "Say it fits", carry=[again["id"]])
    assert typed.status_code == 201, typed.text
    assert last_user(fake_openai) == (
        f"{pointer(again['number'], 1, 'Planner')}\n\n[Message from the user:]\nSay it fits"
    )
    assert (await piece(app, again["id"]))["state"] == "answered"


async def test_the_kept_end_of_proposals_and_an_empty_reply_answer_with_their_stand_ins(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    await client.put("/api/admin/settings", json={"max_file_changes": 1}, headers=as_admin())
    kept_question = await ask(client, fake_openai, planner, "#2", "Write both files?")
    step(fake_openai, call("write_file", {"path": "a.md", "content": "a\n"}, call_id="w1"))
    step(fake_openai, call("write_file", {"path": "b.md", "content": "b\n"}, call_id="w2"))
    # It carries the question, so its writes are proposals; each takes a change.
    kept = await send(client, researcher, "", carry=[kept_question["id"]])
    assert kept.status_code == 201, kept.text
    assert kept.json()["notices"][-1] == toolloop.kept_notice(1, proposed=True)
    assert kept.json()["notices"][-1]["detail"] == (
        "This reply stopped at its limit of 1 file change. The changes it proposed are kept for"
        " you to apply; ask for the rest in your next message."
    )
    empty_question = await ask(client, fake_openai, planner, "#2", "Anything to add?")
    empty = await answer_it(client, fake_openai, researcher, [empty_question["id"]], reply="")
    assert empty.status_code == 201, empty.text
    answers = [p for p in await pieces(app) if p["kind"] == "answer"]
    assert [(p["request_id"], p["text"]) for p in answers] == [
        (
            kept_question["id"],
            (
                "(Researcher stopped at its limit on file changes without writing an answer;"
                " the changes it proposed are kept for the user to apply.)"
            ),
        ),
        (empty_question["id"], "(Researcher finished without writing an answer.)"),
    ]


# --- what a send may carry ---------------------------------------------------------


async def test_a_send_carries_only_requests_waiting_in_its_own_chat(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    asked = await ask(client, fake_openai, planner, "#2", "Q?")
    await pass_note(client, fake_openai, planner, "#2", "just a note")
    note = next(p for p in await pieces(app) if p["kind"] == "note")
    bobs_project = await new_project(client, uid="bob")
    bobs_chat = await titled_as_bob(client, bobs_project)
    simple = await client.post(
        "/api/conversations", json={"endpoint_id": "ep-1", "model": "test-model"}, headers=ALICE
    )
    cases = [
        (planner, [asked["id"]], 404, "mail not found"),  # not addressed to this chat
        (researcher, ["0" * 32], 404, "mail not found"),
        (simple.json()["id"], [asked["id"]], 404, "mail not found"),
        (researcher, [note["id"]], 422, {"error": "not_a_request"}),
    ]
    for chat, carry, status, detail_ in cases:
        refused = await send(client, chat, "", carry=carry)
        assert (refused.status_code, refused.json()["detail"]) == (status, detail_), chat
    # Another user's id is the same 404, whoever's chat names it.
    bobs = await client.post(
        f"/api/conversations/{bobs_chat}/messages",
        json={"content": "", "carry": [asked["id"]]},
        headers=as_user("bob"),
    )
    assert (bobs.status_code, bobs.json()["detail"]) == (404, "mail not found")
    too_many = await send(client, researcher, "", carry=[f"{n:032x}" for n in range(17)])
    assert too_many.status_code == 422
    assert await answer_it(client, fake_openai, researcher, [asked["id"]]) is not None
    again = await send(client, researcher, "", carry=[asked["id"]])
    assert (again.status_code, again.json()["detail"]) == (
        409,
        {"error": "request_unavailable", "reason": "answered"},
    )
    assert (await piece(app, note["id"]))["state"] == "read"


async def titled_as_bob(client: httpx.AsyncClient, project_id: str) -> str:
    response = await client.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model", "project_id": project_id},
        headers=as_user("bob"),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def test_a_question_that_went_before_the_insert_stops_the_send_before_any_write(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    asked = await ask(client, fake_openai, planner, "#2", "Q?")
    real = mail.claim

    async def dismissed_first(conn: Any, *args: Any, **kwargs: Any) -> list[str]:
        # In the insert's own transaction: as if another device's Dismiss had
        # committed just before.
        await conn.execute(
            "UPDATE mail SET state = 'dismissed', closed_at = 'now' WHERE id = ?", (asked["id"],)
        )
        return await real(conn, *args, **kwargs)

    monkeypatch.setattr(mail, "claim", dismissed_first)
    for content in ("", "Keep it short"):
        buffered = await send(client, researcher, content, carry=[asked["id"]])
        assert buffered.status_code == 409, buffered.text
        assert buffered.json() == {"error": "request_unavailable", "draft": content}
        streamed = await send(client, researcher, content, carry=[asked["id"]], stream=True)
        assert sse(streamed)[-1]["error"] == "request_unavailable"
        assert await rows(app, researcher) == []
    assert await draft_of(app, researcher) == "Keep it short"
    assert (await piece(app, asked["id"]))["state"] == "queued"  # rolled back with the insert


async def test_a_waiting_question_taken_before_the_insert_stops_send_now(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    outer = await ask(client, fake_openai, planner, "#2", "Outer?")
    step(fake_openai, call("send_message", {"to": "#3", "text": "Inner?", "wants_reply": True}))
    answer(fake_openai, "waiting on Critic")
    assert (await send(client, researcher, "", carry=[outer["id"]])).status_code == 201
    inner = next(p for p in await pieces(app) if p["recipient_id"] == critic)
    assert (await answer_it(client, fake_openai, critic, [inner["id"]])).status_code == 201
    sub_answer = next(p for p in await pieces(app) if p["kind"] == "answer")
    real = mail.claim

    async def withdrawn_first(conn: Any, *args: Any, **kwargs: Any) -> list[str]:
        await conn.execute(
            "UPDATE mail SET state = 'withdrawn', closed_at = 'now' WHERE id = ?", (outer["id"],)
        )
        return await real(conn, *args, **kwargs)

    monkeypatch.setattr(mail, "claim", withdrawn_first)
    refused = await send(client, researcher, "", carry=[outer["id"]])
    assert (refused.status_code, refused.json()["error"]) == (409, "request_unavailable")
    assert (await piece(app, sub_answer["id"]))["state"] == "queued"
    assert (await piece(app, outer["id"]))["state"] == "read"


async def test_what_the_question_needs_must_fit_or_nothing_is_sent(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    (planner,) = await garden(app, client, "Planner")
    researcher = await small_chat(app, client, fake_openai, planner)
    asked = await ask(client, fake_openai, planner, "#2", "word " * 2000)
    await execute(
        app, "UPDATE model_settings SET context_length = 3500 WHERE model = 'small-model'"
    )
    for content in ("", "Answer briefly"):
        refused = await send(client, researcher, content, carry=[asked["id"]])
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"] == {
            "error": "mail_does_not_fit",
            "waiting": 1,
            "answering": True,
        }
    assert (await piece(app, asked["id"]))["state"] == "queued"
    assert await rows(app, researcher) == []


async def test_an_arrived_answer_too_long_for_the_window_rides_as_its_label_saying_so(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, critic = await garden(app, client, "Planner", "Critic")
    researcher = await small_chat(app, client, fake_openai, planner)
    outer = await ask(client, fake_openai, planner, "#3", "Is the plan sound?")
    step(fake_openai, call("send_message", {"to": "#2", "text": "Check it?", "wants_reply": True}))
    answer(fake_openai, "Asked Critic.")
    assert (await send(client, researcher, "", carry=[outer["id"]])).status_code == 201
    inner = next(p for p in await pieces(app) if p["recipient_id"] == critic)
    long = await answer_it(client, fake_openai, critic, [inner["id"]], reply="word " * 3000)
    assert long.status_code == 201, long.text
    arrived = next(p for p in await pieces(app) if p["kind"] == "answer")
    # The answer alone is more than the small model's window will ever hold.
    await execute(
        app, "UPDATE model_settings SET context_length = 3500 WHERE model = 'small-model'"
    )
    left_out = (
        f"[Answer from chat #2 “Critic” to your request R{inner['number']} (another chat's"
        f" model, not the user): it was too long to fit in this conversation"
        f" ({len(arrived['text']):,} characters), so it was left out.]"
    )
    answer(fake_openai, "Sound, as far as I can tell.")
    done = await send(client, researcher, "", carry=[outer["id"]])
    assert done.status_code == 201, done.text
    sent = f"{pointer(outer['number'], 1, 'Planner')}\n\n{left_out}" + asks_for(
        f"Planner's request R{outer['number']}", "Planner", ARRIVED
    )
    assert last_user(fake_openai) == sent
    assert (await piece(app, outer["id"]))["state"] == "answered"
    stored = await piece(app, arrived["id"])
    assert (stored["state"], stored["hold"]) == ("read", "left_out")
    assert [p["hold"] for p in done.json()["user_message"]["mail"]] == [None, "left_out"]
    assert [n for n in done.json()["notices"] if n["code"] == "mail_left_out"] == [
        {
            "code": "mail_left_out",
            "detail": (
                "Critic's answer was too long for this chat's window, so the reply was told it"
                " was left out. To answer with it, Undo and make room (Compact, or a model with"
                " a larger window)."
            ),
            "count": 1,
        }
    ]
    # The next turn reads the history as it was sent.
    answer(fake_openai, "ok")
    assert (await send(client, researcher, "next")).status_code == 201
    assert sent in user_messages(fake_openai)
    last = (await detail(client, researcher))["messages"][-1]
    assert (
        await client.post(f"/api/conversations/{researcher}/undo", headers=ALICE)
    ).status_code == 200, last
    # Undo of the reply that answered: the answer goes back whole, to wait for
    # a send for the question it came back for, which waits again.
    preview = (
        await client.get(f"/api/conversations/{researcher}/file-changes", headers=ALICE)
    ).json()
    (returned,) = preview["mail"]["returned"]
    assert returned["id"] == arrived["id"]
    assert returned["closing_for"] == {
        "id": outer["id"],
        "number": outer["number"],
        "from": {"id": planner, "number": 1, "title": "Planner"},
    }
    undone = await client.post(
        f"/api/conversations/{researcher}/undo",
        json={"mail": preview["mail_digest"]},
        headers=ALICE,
    )
    assert undone.status_code == 200, undone.text
    back = await piece(app, arrived["id"])
    assert (back["state"], back["hold"], back["text"]) == ("queued", "returned", arrived["text"])
    assert (await piece(app, outer["id"]))["state"] == "read"
    (entry,) = (await detail(client, researcher))["answering"]
    assert [p["id"] for p in entry["closing"]] == [arrived["id"]]


async def test_what_rides_is_dropped_before_an_answer_left_out_is_given_up(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planner, critic = await garden(app, client, "Planner", "Critic")
    researcher = await small_chat(app, client, fake_openai, planner)
    outer = await ask(client, fake_openai, planner, "#3", "Is the plan sound?")
    step(fake_openai, call("send_message", {"to": "#2", "text": "Check it?", "wants_reply": True}))
    answer(fake_openai, "Asked Critic.")
    assert (await send(client, researcher, "", carry=[outer["id"]])).status_code == 201
    inner = next(p for p in await pieces(app) if p["recipient_id"] == critic)
    assert (await answer_it(client, fake_openai, critic, [inner["id"]], reply="word " * 3000))
    await pass_note(client, fake_openai, planner, "#3", "note " * 1500)
    note = next(p for p in await pieces(app) if p["kind"] == "note")
    await execute(
        app, "UPDATE model_settings SET context_length = 3500 WHERE model = 'small-model'"
    )
    real = mail.select_carried

    def let_everything_ride(plan: mail.Plan, room: int) -> list[mail.Piece] | None:
        chosen = real(plan, room)
        assert chosen is not None
        taken = {p.id for p in chosen}
        return [*chosen, *(p for p in plan.riding if p.id not in taken)]

    # An estimate that let the note ride: the assembly as sent drops it, and
    # still carries what the question needs, the answer left out as chosen.
    monkeypatch.setattr(mail, "select_carried", let_everything_ride)
    answer(fake_openai, "Sound.")
    done = await send(client, researcher, "", carry=[outer["id"]])
    assert done.status_code == 201, done.text
    assert [n["code"] for n in done.json()["notices"]] == ["mail_left_out", "mail_left_waiting"]
    assert [p["hold"] for p in done.json()["user_message"]["mail"]] == [None, "left_out"]
    assert (await piece(app, note["id"]))["state"] == "queued"
    assert (await piece(app, outer["id"]))["state"] == "answered"


async def test_the_real_assembly_refuses_what_the_estimate_let_through(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_openai: FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (planner,) = await garden(app, client, "Planner")
    researcher = await small_chat(app, client, fake_openai, planner)
    asked = await ask(client, fake_openai, planner, "#2", "word " * 2000)
    await execute(
        app, "UPDATE model_settings SET context_length = 3500 WHERE model = 'small-model'"
    )
    # An estimate that let everything through: the assembly as sent still decides.
    monkeypatch.setattr(mail, "select_carried", lambda plan, room: [*plan.pieces, *plan.riding])
    refused = await send(client, researcher, "Answer briefly", carry=[asked["id"]])
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["answering"] is True
    assert await rows(app, researcher) == []


async def test_a_request_to_a_chat_whose_model_is_off_is_not_sent(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    (planner,) = await garden(app, client, "Planner")
    await small_chat(app, client, fake_openai, planner)
    await execute(app, "UPDATE model_settings SET enabled = 0 WHERE model = 'small-model'")
    step(
        fake_openai,
        call("send_message", {"to": "#2", "text": "Q?", "wants_reply": True}, call_id="m1"),
        call("send_message", {"to": "#2", "text": "FYI"}, index=1, call_id="m2"),
    )
    answer(fake_openai, "done")
    response = await send(client, planner, "ask and tell")
    assert response.status_code == 201, response.text
    request_row, note_row = (m for m in response.json()["step_messages"] if m["role"] == "tool")
    assert request_row["tool_status"] == "error" and request_row["sent"] is None
    assert request_row["content"].startswith(
        "Not sent: chat #2 “Researcher”'s model isn't available right now"
    )
    assert note_row["content"].endswith("so it will see the note once it is.")
    assert [(p["kind"], p["state"]) for p in await pieces(app)] == [("note", "queued")]


# --- Dismiss ------------------------------------------------------------------------


async def test_dismiss_tells_the_asker_and_keeps_the_question_in_view_until_the_next_message(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    asked = await ask(client, fake_openai, planner, "#2", "Q?")
    foreign = await client.post(
        f"/api/mail/{asked['id']}/dismiss", headers=as_user("bob") | JSON
    )
    assert foreign.status_code == 404
    response = await client.post(f"/api/mail/{asked['id']}/dismiss", headers=ALICE)
    assert response.status_code == 200, response.text
    assert (response.json()["kind"], response.json()["state"]) == ("request", "dismissed")
    again = await client.post(f"/api/mail/{asked['id']}/dismiss", headers=ALICE)
    assert again.status_code == 409
    assert again.json()["detail"] == {"error": "not_waiting", "state": "dismissed"}
    shown = await detail(client, researcher)
    assert [(p["id"], p["state"]) for p in shown["inbox"]] == [(asked["id"], "dismissed")]
    (notice,) = (await detail(client, planner))["waiting_mail"]
    assert (notice["kind"], notice["reason"], notice["request_id"]) == (
        "notice",
        "dismissed",
        asked["id"],
    )
    assert notice["from"] is None and notice["about"]["title"] == "Researcher"
    refused = await send(client, researcher, "", carry=[asked["id"]])
    assert refused.json()["detail"] == {"error": "request_unavailable", "reason": "dismissed"}
    answer(fake_openai, "ok")
    assert (await send(client, researcher, "next")).status_code == 201
    assert (await detail(client, researcher))["inbox"] == []
    answer(fake_openai, "I'll manage.")
    assert (await send(client, planner, "")).status_code == 201
    assert last_user(fake_openai) == (
        f"[About your request R{asked['number']} to chat #2 “Researcher” (from the app, not the"
        f" user): the user dismissed it, so no answer will come.]{PASSED_ON}"
    )


# --- Stop and Undo of an answering reply ---------------------------------------------


async def test_a_stopped_answer_puts_the_question_back_and_only_the_typed_text_in_the_draft(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    asked = await ask(client, fake_openai, planner, "#2", "Q?")
    gate = asyncio.Event()
    fake_openai.script_stream(["half", gate, " an answer"])
    task = asyncio.create_task(
        send(client, researcher, "Answer carefully", carry=[asked["id"]], stream=True)
    )
    await wait_until(lambda: hub.get(researcher) is not None and hub.get(researcher).turn_id)
    assert (await piece(app, asked["id"]))["state"] == "delivered"
    try:
        stop = await client.post(f"/api/conversations/{researcher}/cancel", headers=ALICE)
        assert stop.status_code == 200, stop.text
    finally:
        gate.set()
    assert sse(await task)[-1]["type"] == "cancelled"
    request = await piece(app, asked["id"])
    assert (request["state"], request["hold"], request["delivered_in_message_id"]) == (
        "queued",
        "returned",
        None,
    )
    assert await draft_of(app, researcher) == "Answer carefully"
    assert [p["kind"] for p in await pieces(app)] == ["request"]
    assert [(p["id"], p["hold"]) for p in (await detail(client, researcher))["inbox"]] == [
        (asked["id"], "returned")
    ]
    # Answer again: the returned question is answered like any.
    assert (await answer_it(client, fake_openai, researcher, [asked["id"]])).status_code == 201
    assert [p["state"] for p in await pieces(app)] == ["answered", "queued"]


async def test_a_stopped_send_now_puts_the_answers_back_and_the_question_stays_taken_up(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    outer = await ask(client, fake_openai, planner, "#2", "Outer?")
    step(fake_openai, call("send_message", {"to": "#3", "text": "Inner?", "wants_reply": True}))
    answer(fake_openai, "waiting")
    assert (await send(client, researcher, "", carry=[outer["id"]])).status_code == 201
    inner = next(p for p in await pieces(app) if p["recipient_id"] == critic)
    assert (await answer_it(client, fake_openai, critic, [inner["id"]])).status_code == 201
    sub_answer = next(p for p in await pieces(app) if p["kind"] == "answer")
    gate = asyncio.Event()
    fake_openai.script_stream(["half", gate, " more"])
    task = asyncio.create_task(send(client, researcher, "", carry=[outer["id"]], stream=True))
    await wait_until(lambda: hub.get(researcher) is not None and hub.get(researcher).turn_id)
    try:
        await client.post(f"/api/conversations/{researcher}/cancel", headers=ALICE)
    finally:
        gate.set()
    assert sse(await task)[-1]["type"] == "cancelled"
    assert (await piece(app, outer["id"]))["state"] == "read"
    back = await piece(app, sub_answer["id"])
    assert (back["state"], back["hold"]) == ("queued", "returned")
    (entry,) = (await detail(client, researcher))["answering"]
    assert [p["id"] for p in entry["closing"]] == [sub_answer["id"]]


async def test_undo_of_the_answering_reply_takes_the_waiting_answer_back_and_the_question_waits(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    asked = await ask(client, fake_openai, planner, "#2", "Q?")
    response = await answer_it(client, fake_openai, researcher, [asked["id"]], "Go", reply="A1")
    reply = next(p for p in await pieces(app) if p["kind"] == "answer")
    preview = (
        await client.get(f"/api/conversations/{researcher}/file-changes", headers=ALICE)
    ).json()
    assert [p["id"] for p in preview["mail"]["withdrawn"]] == [reply["id"]]
    assert [p["id"] for p in preview["mail"]["answered"]] == [asked["id"]]
    assert preview["mail"]["kept"] == [] and preview["mail"]["replies"] == []
    last = (await detail(client, researcher))["messages"][-1]
    undone = await client.post(
        f"/api/conversations/{researcher}/undo",
        json={
            "user_id": response.json()["turn_id"],
            "reply_id": last["id"],
            "mail": preview["mail_digest"],
        },
        headers=ALICE,
    )
    assert undone.status_code == 200, undone.text
    assert undone.json()["draft"] == "Go"
    back = await piece(app, asked["id"])
    assert (back["state"], back["hold"]) == ("queued", "returned")
    taken = await piece(app, reply["id"])
    assert (taken["state"], taken["reason"]) == ("withdrawn", "undone")
    assert (await detail(client, planner))["waiting_mail"] == []
    assert [p["id"] for p in (await detail(client, researcher))["inbox"]] == [asked["id"]]
    # Answered again, and this time the asker reads it: Undo then keeps it answered.
    again = await answer_it(client, fake_openai, researcher, [asked["id"]], reply="A2")
    answer(fake_openai, "thanks")
    assert (await send(client, planner, "")).status_code == 201
    preview = (
        await client.get(f"/api/conversations/{researcher}/file-changes", headers=ALICE)
    ).json()
    second = next(p for p in await pieces(app) if p["kind"] == "answer" and p["text"] == "A2")
    assert [p["id"] for p in preview["mail"]["kept"]] == [second["id"]]
    last = (await detail(client, researcher))["messages"][-1]
    undone = await client.post(
        f"/api/conversations/{researcher}/undo",
        json={"user_id": again.json()["turn_id"], "reply_id": last["id"]},
        headers=ALICE,
    )
    assert undone.status_code == 200, undone.text
    assert (await piece(app, asked["id"]))["state"] == "answered"
    assert (await piece(app, second["id"]))["state"] == "read"


async def test_undo_of_the_asking_turn_withdraws_the_answer_waiting_for_it(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    asked = await ask(client, fake_openai, planner, "#2", "Q?")
    stale_preview = (
        await client.get(f"/api/conversations/{planner}/file-changes", headers=ALICE)
    ).json()
    assert await answer_it(client, fake_openai, researcher, [asked["id"]]) is not None
    reply = next(p for p in await pieces(app) if p["kind"] == "answer")
    preview = (await client.get(f"/api/conversations/{planner}/file-changes", headers=ALICE)).json()
    assert [p["id"] for p in preview["mail"]["replies"]] == [reply["id"]]
    assert [p["id"] for p in preview["mail"]["kept"]] == [asked["id"]]
    # The confirm was worded before the answer came: the digest no longer holds.
    refused = await client.post(
        f"/api/conversations/{planner}/undo",
        json={"mail": stale_preview["mail_digest"]},
        headers=ALICE,
    )
    assert refused.status_code == 409 and refused.json()["detail"] == {"error": "mail_changed"}
    undone = await client.post(
        f"/api/conversations/{planner}/undo",
        json={"mail": preview["mail_digest"]},
        headers=ALICE,
    )
    assert undone.status_code == 200, undone.text
    assert (await piece(app, reply["id"]))["state"] == "withdrawn"
    assert (await piece(app, asked["id"]))["state"] == "answered"
    assert (await detail(client, planner))["waiting_mail"] == []


async def test_undo_of_the_answer_after_the_asker_took_its_question_back_leaves_it_answered(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    project_id = await project_of(app, planner)
    asked = await ask(client, fake_openai, planner, "#2", "Q?")
    assert (await answer_it(client, fake_openai, researcher, [asked["id"]])).status_code == 201
    reply = next(p for p in await pieces(app) if p["kind"] == "answer")
    # The asker's Undo takes its question back, and the answer waiting there with it.
    undone = await client.post(f"/api/conversations/{planner}/undo", headers=ALICE)
    assert undone.status_code == 200, undone.text
    assert (await piece(app, reply["id"]))["state"] == "withdrawn"
    assert (await detail(client, planner))["messages"] == []
    # The answerer's Undo then withdrew nothing: the question it answered is
    # gone from the asker's history, so it never waits again.
    undone = await client.post(f"/api/conversations/{researcher}/undo", headers=ALICE)
    assert undone.status_code == 200, undone.text
    request = await piece(app, asked["id"])
    assert (request["state"], request["hold"]) == ("answered", None)
    assert (await detail(client, researcher))["inbox"] == []
    assert (await detail(client, planner))["waiting_mail"] == []
    assert await listed(client, project_id) == {planner: (0, 0), researcher: (0, 0)}
    assert [p["kind"] for p in await pieces(app)] == ["request", "answer"]


async def test_undo_names_a_question_another_chat_took_up_as_taken_back(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    outer = await ask(client, fake_openai, planner, "#2", "Is the plan sound?")
    step(fake_openai, call("send_message", {"to": "#3", "text": "Soil?", "wants_reply": True}))
    answer(fake_openai, "Asked Critic.")
    assert (await send(client, researcher, "", carry=[outer["id"]])).status_code == 201
    assert (await piece(app, outer["id"]))["state"] == "read"
    preview = (await client.get(f"/api/conversations/{planner}/file-changes", headers=ALICE)).json()
    assert [(p["id"], p["state"]) for p in preview["mail"]["withdrawn"]] == [
        (outer["id"], "read")
    ]
    assert preview["mail"]["kept"] == []
    undone = await client.post(
        f"/api/conversations/{planner}/undo",
        json={"mail": preview["mail_digest"]},
        headers=ALICE,
    )
    assert undone.status_code == 200, undone.text
    taken = await piece(app, outer["id"])
    assert (taken["state"], taken["reason"]) == ("withdrawn", "undone")
    assert next(p for p in await pieces(app) if p["recipient_id"] == critic)["state"] == "queued"


# --- deletes ------------------------------------------------------------------------


async def mail_summary(client: httpx.AsyncClient, chat: str) -> dict[str, list[str]]:
    response = await client.get(f"/api/conversations/{chat}/mail-summary", headers=ALICE)
    assert response.status_code == 200, response.text
    return {group: [p["id"] for p in found] for group, found in response.json().items()}


async def delete(client: httpx.AsyncClient, chat: str) -> None:
    response = await client.delete(f"/api/conversations/{chat}", headers=ALICE)
    assert response.status_code == 204, response.text


async def test_deleting_the_chat_asked_withdraws_its_questions_in_every_state_and_tells_askers(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher, critic, scribe = await garden(
        app, client, "Planner", "Researcher", "Critic", "Scribe"
    )
    waiting = await ask(client, fake_openai, planner, "#2", "Waiting?")
    taken_up = await ask(client, fake_openai, scribe, "#2", "Taken up?")
    step(fake_openai, call("send_message", {"to": "#3", "text": "Inner?", "wants_reply": True}))
    answer(fake_openai, "asked Critic")
    assert (await send(client, researcher, "", carry=[taken_up["id"]])).status_code == 201
    inner = next(p for p in await pieces(app) if p["recipient_id"] == critic)
    await pass_note(client, fake_openai, researcher, "#1", "a note to Planner")
    note = next(p for p in await pieces(app) if p["kind"] == "note")
    summary = await mail_summary(client, researcher)
    assert summary["questions"] == [waiting["id"], taken_up["id"]]
    assert summary["asked"] == [] and summary["unsent"] == [inner["id"], note["id"]]
    empty = await client.post(
        "/api/conversations", json={"endpoint_id": "ep-1", "model": "test-model"}, headers=ALICE
    )
    assert await mail_summary(client, empty.json()["id"]) == {
        "unsent": [],
        "asked": [],
        "questions": [],
        "waiting": [],
    }
    await delete(client, researcher)
    outcome = {p["id"]: (p["state"], p["reason"]) for p in await pieces(app)}
    assert outcome[waiting["id"]] == ("withdrawn", "recipient_deleted")
    assert outcome[taken_up["id"]] == ("withdrawn", "recipient_deleted")
    assert outcome[inner["id"]] == ("withdrawn", "sender_deleted")
    assert outcome[note["id"]] == ("withdrawn", "sender_deleted")
    assert (await detail(client, critic))["inbox"] == []
    for asker, request in ((planner, waiting), (scribe, taken_up)):
        (notice,) = (await detail(client, asker))["waiting_mail"]
        assert (notice["reason"], notice["request_id"]) == ("recipient_deleted", request["id"])
    answer(fake_openai, "understood")
    assert (await send(client, planner, "")).status_code == 201
    assert last_user(fake_openai) == (
        f"[About your request R{waiting['number']} (from the app, not the user): chat #2"
        f" “Researcher” was deleted before answering.]{PASSED_ON}"
    )


async def test_a_question_to_a_chat_deleted_mid_reply_and_its_notice_join_the_replys_chain(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    outer = await ask(client, fake_openai, planner, "#2", "Is the plan sound?")
    step(fake_openai, call("send_message", {"to": "#3", "text": "Soil?", "wants_reply": True}))
    gate = asyncio.Event()
    fake_openai.script_stream(["Asked", gate, " Critic."])
    task = asyncio.create_task(send(client, researcher, "", carry=[outer["id"]], stream=True))

    async def asked_critic() -> bool:
        return any(p["recipient_id"] == critic for p in await pieces(app))

    try:
        await wait_until(asked_critic)
        # Critic goes while the reply that asked it is still running.
        await delete(client, critic)
    finally:
        gate.set()
    assert sse(await task)[-1]["type"] == "done"
    turn = (await detail(client, researcher))["messages"][0]["id"]
    ((chain_id,),) = await query(app, "SELECT id FROM mail_chains WHERE started_in = ?", turn)
    inner = next(p for p in await pieces(app) if p["text"] == "Soil?")
    assert (inner["state"], inner["reason"], inner["chain_id"]) == (
        "withdrawn",
        "recipient_deleted",
        chain_id,
    )
    (notice,) = [p for p in await pieces(app) if p["kind"] == "notice"]
    assert (notice["recipient_id"], notice["request_id"], notice["chain_id"]) == (
        researcher,
        inner["id"],
        chain_id,
    )
    assert (await query(app, "SELECT chain_id FROM messages WHERE id = ?", turn)) == [
        (chain_id,)
    ]
    # The notice closes the sub-question, unseen: the question waits for it.
    assert (await piece(app, outer["id"]))["state"] == "read"
    answer(fake_openai, "Sound, without Critic.")
    assert (await send(client, researcher, "", carry=[outer["id"]])).status_code == 201
    assert (await piece(app, outer["id"]))["state"] == "answered"


async def test_deleting_the_asker_withdraws_its_question_and_the_answer_waiting_for_it(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    answered = await ask(client, fake_openai, planner, "#2", "Answered?")
    unanswered = await ask(client, fake_openai, planner, "#3", "Unanswered?")
    assert await answer_it(client, fake_openai, researcher, [answered["id"]]) is not None
    reply = next(p for p in await pieces(app) if p["kind"] == "answer")
    summary = await mail_summary(client, planner)
    assert summary["unsent"] == [unanswered["id"]] and summary["waiting"] == [reply["id"]]
    await delete(client, planner)
    outcome = {p["id"]: (p["state"], p["reason"]) for p in await pieces(app)}
    assert outcome[unanswered["id"]] == ("withdrawn", "sender_deleted")
    assert outcome[reply["id"]] == ("withdrawn", "asker_deleted")
    assert outcome[answered["id"]] == ("answered", None)
    assert (await detail(client, critic))["inbox"] == []
    shown = (await detail(client, researcher))["messages"][0]["answers"]
    assert [(p["id"], p["state"], p["reason"]) for p in shown] == [
        (reply["id"], "withdrawn", "asker_deleted")
    ]


# --- the reminder ------------------------------------------------------------------


async def test_send_now_on_a_question_since_summarized_restates_it_first(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher, critic = await garden(app, client, "Planner", "Researcher", "Critic")
    outer = await ask(client, fake_openai, planner, "#2", "Is the plan sound?")
    step(fake_openai, call("send_message", {"to": "#3", "text": "Soil?", "wants_reply": True}))
    answer(fake_openai, "asked Critic")
    assert (await send(client, researcher, "", carry=[outer["id"]])).status_code == 201
    inner = next(p for p in await pieces(app) if p["recipient_id"] == critic)
    assert (await answer_it(client, fake_openai, critic, [inner["id"]], reply="Fine.")).is_success
    # The turn that carried the question is summarized away since.
    (last,) = await query(
        app,
        "SELECT id FROM messages WHERE conversation_id = ? ORDER BY created_at DESC, rowid DESC"
        " LIMIT 1",
        researcher,
    )
    await execute(
        app,
        "UPDATE conversations SET summary = 'Earlier: a question came.', summary_upto_message_id"
        " = ?, summary_created_at = ? WHERE id = ?",
        last[0],
        "2000-01-01T00:00:00+00:00",
        researcher,
    )
    answer(fake_openai, "Sound.")
    response = await send(client, researcher, "", carry=[outer["id"]])
    assert response.status_code == 201, response.text
    reminder = (
        f"[Reminder (from the app, not the user): request R{outer['number']} from chat #1"
        " “Planner” is still waiting for your answer. Its text, from before this conversation"
        f' was summarized:]\n\n```text name="request R{outer["number"]} from chat 1"\nIs the'
        " plan sound?\n```"
    )
    assert last_user(fake_openai) == (
        f"{reminder}\n\n{answer_block(inner['number'], 3, 'Critic', 'Fine.', '````')}"
        + asks_for(f"Planner's request R{outer['number']}", "Planner", ARRIVED)
    )
    stored = [p for p in await pieces(app) if p["reason"] == "reminder"]
    assert [(p["kind"], p["state"], p["delivered_in_message_id"]) for p in stored] == [
        ("notice", "read", response.json()["turn_id"])
    ]
    assert (await piece(app, outer["id"]))["state"] == "answered"
    # Never counted as waiting anywhere: it rode the turn it was made for.
    assert (await detail(client, researcher))["waiting_mail"] == []
    critics = next(p for p in await pieces(app) if p["request_id"] == inner["id"])
    # Undo's question never lists it as going back: Undo withdraws it. What
    # it rode with goes back to wait for the question, whose answer is
    # still waiting at Planner.
    preview = (
        await client.get(f"/api/conversations/{researcher}/file-changes", headers=ALICE)
    ).json()
    assert [p["id"] for p in preview["mail"]["returned"]] == [critics["id"]]
    assert preview["mail"]["returned"][0]["closing_for"]["id"] == outer["id"]
    # Once Planner has the answer, the question stays answered: what rode
    # with it goes back to ride the next message instead.
    answer(fake_openai, "Thanks.")
    assert (await send(client, planner, "")).status_code == 201
    preview = (
        await client.get(f"/api/conversations/{researcher}/file-changes", headers=ALICE)
    ).json()
    (returned,) = preview["mail"]["returned"]
    assert returned["id"] == critics["id"] and "closing_for" not in returned
    undone = await client.post(
        f"/api/conversations/{researcher}/undo",
        json={"mail": preview["mail_digest"]},
        headers=ALICE,
    )
    assert undone.status_code == 200, undone.text
    assert (await piece(app, stored[0]["id"]))["state"] == "withdrawn"
    assert (await piece(app, outer["id"]))["state"] == "answered"
    assert [p["id"] for p in (await detail(client, researcher))["waiting_mail"]] == [
        critics["id"]
    ]


def test_the_summary_keeps_an_unanswered_requests_number_when_one_was_carried() -> None:
    plain = compaction.summary_instruction(used_tools=False)
    reported = plain.replace(", without narrating who said what", "")
    assert compaction.summary_instruction(used_tools=False, carried_requests=True) == (
        f"{reported} {compaction.MAIL_CLAUSE} {compaction.REQUESTS_CLAUSE}"
    )
    assert "R7" in compaction.REQUESTS_CLAUSE
    assert compaction.summary_instruction(used_tools=False, carried_mail=True) == (
        f"{reported} {compaction.MAIL_CLAUSE}"
    )


# --- the project page, owner-only ----------------------------------------------------


async def test_the_waiting_view_is_the_owners_and_names_its_view(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, _ = await garden(app, client, "Planner", "Researcher")
    project_id = await project_of(app, planner)
    await ask(client, fake_openai, planner, "#2", "Q?")
    for uid in ("bob",):
        foreign = await client.get(
            f"/api/projects/{project_id}/mail", params={"view": "waiting"}, headers=as_user(uid)
        )
        assert foreign.status_code == 404
    bogus = await client.get(
        f"/api/projects/{project_id}/mail", params={"view": "everything"}, headers=ALICE
    )
    assert bogus.status_code == 422
    recent = await client.get(
        f"/api/projects/{project_id}/mail", params={"view": "recent"}, headers=ALICE
    )
    assert recent.json() == {"view": "recent", "mail": []}  # recent lists notes only


# --- the history of a chat with no mail, byte for byte ------------------------------

# The sha256 of ``pre_m12_history`` computed with the code as it was before
# messaging existed (the release before mail): a row with no mail must render
# exactly as it did then, or every chat re-reads its conversation.
PRE_M12_HISTORY_SHA256 = "4d30dde54645aadaf3b42cec21b125e7da66e60375f1589414cb455220b12300"


async def pre_m12_history(history_message: Any, data_dir: Path) -> str:
    """A history of rows with no mail — plain text, a fence left open,
    reasoning replayed and not, a text file, a picture with and without
    vision, a PDF's pages, a file gone, the meter's estimate — through
    ``history_message``; the sha256 of every message as JSON."""
    root = data_dir / "attachments"
    root.mkdir(parents=True, exist_ok=True)
    (root / "notes.txt").write_bytes("﻿bed one\n```\nbed two “quoted”\n".encode())
    (root / "pic.png").write_bytes(bytes(range(256)))
    text = {
        "id": "a1", "kind": "text", "filename": "notes.txt", "mime": "text/plain",
        "stored_path": "attachments/notes.txt", "token_estimate": 7,
    }
    image = {
        "id": "a2", "kind": "image", "filename": "pic.png", "mime": "image/png",
        "stored_path": "attachments/pic.png", "token_estimate": 0,
    }
    document = {
        "id": "a3", "kind": "document", "filename": "d.pdf", "mime": "application/pdf",
        "stored_path": "attachments/d.pdf", "token_estimate": 0,
    }
    page = {**image, "id": "a4", "source_id": "a3", "page": 1}
    gone = {**text, "id": "a5", "filename": "gone.txt", "stored_path": "attachments/gone.txt"}
    user = {"role": "user", "reasoning": None}
    rows_: list[tuple[dict[str, Any], list[dict[str, Any]]]] = [
        ({**user, "id": "u1", "content": "Plan the garden ``` beds", "turn_id": "u1"}, []),
        (
            {"id": "r1", "role": "assistant", "content": "Here is a plan.",
             "reasoning": "thinking it over", "turn_id": "u1"},
            [],
        ),
        ({**user, "id": "u2", "content": "See the file", "turn_id": "u2"}, [text]),
        ({**user, "id": "u3", "content": "", "turn_id": "u3"}, [image]),
        ({**user, "id": "u4", "content": "A document", "turn_id": "u4"}, [document, page]),
        ({**user, "id": "u5", "content": "", "turn_id": "u5"}, [gone]),
        ({**user, "id": "u6", "content": "[Message from the user:] as typed"}, [text, image]),
        ({**user, "id": "u7", "content": "\n  spaced out \t\n\n", "turn_id": "u7"}, []),
        ({**user, "id": "u8", "content": " ", "turn_id": "u8"}, [text]),
    ]
    out: list[Any] = []
    for row, attached in rows_:
        for vision in (True, False):
            for resend in (True, False):
                for estimate in (True, False):
                    out.append(
                        await history_message(
                            row,
                            attached,
                            data_dir,
                            vision=vision,
                            resend_reasoning=resend,
                            estimate_only=estimate,
                        )
                    )
    blob = json.dumps(out, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(blob).hexdigest()


async def test_a_history_with_no_mail_renders_byte_for_byte_as_before_messaging(
    tmp_path: Path,
) -> None:
    assert await pre_m12_history(turnrun._history_message, tmp_path) == (
        PRE_M12_HISTORY_SHA256
    )

    async def carrying_nothing(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return await turnrun._history_message(*args, carried=(), **kwargs)

    assert await pre_m12_history(carrying_nothing, tmp_path / "again") == PRE_M12_HISTORY_SHA256


async def test_a_carried_request_never_changes_what_a_row_without_mail_sends(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    answer(fake_openai, "ok")
    assert (await send(client, researcher, "before ``` any question")).status_code == 201
    asked = await ask(client, fake_openai, planner, "#2", "Q?")
    assert (await answer_it(client, fake_openai, researcher, [asked["id"]])).status_code == 201
    answer(fake_openai, "ok")
    assert (await send(client, researcher, "after")).status_code == 201
    users = [m["content"] for m in bodies(fake_openai)[-1]["messages"] if m["role"] == "user"]
    assert users[0] == "before ``` any question" and users[-1] == "after"
    assert users[1].startswith("[Request R")
