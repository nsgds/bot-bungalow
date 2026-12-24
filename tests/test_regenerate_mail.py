"""M20 with mail: a regenerated turn carries again what it carried — the notes
by the usual rule, the requests it answered by ``carry`` — and one that would
send nothing (its answer already read, no text) is ``not_regenerable``."""

from typing import Any

import httpx
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_answering import answer_it, ask, piece, pieces
from test_messaging import detail, garden, last_user, mail_rows, pass_note
from test_tool_loop import ALICE, answer, send

JSON = {"Content-Type": "application/json"}


async def file_changes(client: httpx.AsyncClient, chat: str) -> dict[str, Any]:
    response = await client.get(f"/api/conversations/{chat}/file-changes", headers=ALICE)
    assert response.status_code == 200, response.text
    return response.json()


async def regenerate(client: httpx.AsyncClient, chat: str, **extra: Any) -> httpx.Response:
    messages = (await detail(client, chat))["messages"]
    user = next(m for m in reversed(messages) if m["role"] == "user")
    body = {"user_id": user["id"], "reply_id": messages[-1]["id"], **extra}
    return await client.post(
        f"/api/conversations/{chat}/regenerate", json=body, headers=ALICE | JSON
    )


async def test_a_regenerated_answer_answers_the_request_again(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    asked = await ask(client, fake_openai, planner, "#2", "Q?")
    await answer_it(client, fake_openai, researcher, [asked["id"]], reply="A1")
    first = next(p for p in await pieces(app) if p["kind"] == "answer")
    preview = await file_changes(client, researcher)
    answer(fake_openai, "A2")
    response = await regenerate(client, researcher, mail=preview["mail_digest"])
    assert response.status_code == 201, response.text
    notice = next(n for n in response.json()["notices"] if n["code"] == "reply_regenerated")
    assert notice["mail"]["withdrawn"] == 1
    assert (await piece(app, first["id"]))["state"] == "withdrawn"
    answers = [p for p in await pieces(app) if p["kind"] == "answer" and p["state"] != "withdrawn"]
    assert [p["text"] for p in answers] == ["A2"]
    assert (await piece(app, asked["id"]))["state"] == "answered"


async def test_an_answer_already_read_with_no_text_is_not_regenerable(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    asked = await ask(client, fake_openai, planner, "#2", "Q?")
    await answer_it(client, fake_openai, researcher, [asked["id"]], reply="A1")
    answer(fake_openai, "thanks")
    assert (await send(client, planner, "")).status_code == 201  # the asker reads it
    before = await detail(client, researcher)
    response = await regenerate(client, researcher)
    assert response.status_code == 422, response.text
    assert response.json() == {"detail": {"error": "not_regenerable"}}
    assert await detail(client, researcher) == before


async def test_notes_the_turn_carried_ride_the_regenerated_one(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    await pass_note(client, fake_openai, planner, "#2", "the plan")
    answer(fake_openai, "got it")
    await send(client, researcher, "Thanks")
    first = last_user(fake_openai)
    preview = await file_changes(client, researcher)
    answer(fake_openai, "got it again")
    response = await regenerate(client, researcher, mail=preview["mail_digest"])
    assert response.status_code == 201, response.text
    assert last_user(fake_openai) == first
    (row,) = await mail_rows(app)
    assert row["delivered_in_message_id"] == response.json()["turn_id"]
