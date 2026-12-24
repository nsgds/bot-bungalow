"""M20 in an encrypted project: refused while locked, like a send; unlocked,
the re-sent text is read under the key and lands sealed — as the new row,
and as the draft when the re-send fails."""

from collections.abc import AsyncIterator

import httpx
import pytest
from conftest import as_user, seed_model
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from test_encrypted_projects import (  # noqa: F401 (fast_kdf: autouse)
    JSON,
    allow,
    create,
    fast_kdf,
    https_client,
    new_chat,
    raw_db,
)

ALICE = as_user("alice")


@pytest.fixture
async def web(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with await https_client(app) as client:
        yield client


async def sealed_chat(app: FastAPI, web: httpx.AsyncClient) -> str:
    await allow(app, "alice")
    await seed_model(app)
    pid = (await create(web)).json()["id"]
    chat = await new_chat(web, pid)
    response = await web.post(
        f"/api/conversations/{chat}/messages", json={"content": "the canary sings"}, headers=ALICE
    )
    assert response.status_code == 201, response.text
    return chat


async def named(web: httpx.AsyncClient, chat: str) -> dict[str, str]:
    messages = (await web.get(f"/api/conversations/{chat}", headers=ALICE)).json()["messages"]
    return {"user_id": messages[0]["id"], "reply_id": messages[-1]["id"]}


async def column_types(app: FastAPI, chat: str) -> tuple[list[tuple[str]], tuple[str, str]]:
    conn = await raw_db(app)
    try:
        kinds = await (
            await conn.execute(
                "SELECT DISTINCT typeof(content) FROM messages WHERE conversation_id = ?", (chat,)
            )
        ).fetchall()
        row = await (
            await conn.execute("SELECT typeof(draft), '' FROM conversations WHERE id = ?", (chat,))
        ).fetchone()
    finally:
        await conn.close()
    return [tuple(k) for k in kinds], tuple(row)


async def test_locked_refuses_and_unlocked_regenerates_sealed(
    app: FastAPI, web: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    chat = await sealed_chat(app, web)
    body = await named(web, chat)
    async with await https_client(app) as other:
        response = await other.post(
            f"/api/conversations/{chat}/regenerate", json=body, headers=ALICE | JSON
        )
        assert response.status_code == 423, response.text
    response = await web.post(
        f"/api/conversations/{chat}/regenerate", json=body, headers=ALICE | JSON
    )
    assert response.status_code == 201, response.text
    assert response.json()["user_message"]["content"] == "the canary sings"
    kinds, _ = await column_types(app, chat)
    assert kinds == [("blob",)]


async def test_a_failed_regenerate_stores_the_draft_sealed(
    app: FastAPI, web: httpx.AsyncClient, fake_openai: FakeOpenAI
) -> None:
    chat = await sealed_chat(app, web)
    body = await named(web, chat)
    fake_openai.fail_status = 500
    response = await web.post(
        f"/api/conversations/{chat}/regenerate", json=body, headers=ALICE | JSON
    )
    assert response.status_code == 502, response.text
    assert response.json()["draft"] == "the canary sings"
    detail = (await web.get(f"/api/conversations/{chat}", headers=ALICE)).json()
    assert detail["messages"] == [] and detail["draft"] == "the canary sings"
    _, (draft_type, _) = await column_types(app, chat)
    assert draft_type == "blob"
