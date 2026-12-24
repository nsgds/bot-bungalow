"""The send's draft clear, compare-and-clear (M13 step 2, H1): a send names
the client's last-saved draft (``draft_seen``), and the stored draft clears
when it is NULL, equal to that, or a trimmed prefix of the sent text. The
client sends without saving its final edit, so these are its real sequences:
an autosave, then a send of different text, with no PUT in between."""

import asyncio

import httpx
import pytest
from conftest import as_user, seed_model
from fastapi import FastAPI
from test_cancel import cancel, first_delta_buffered
from test_streaming_routes import GatedFake, get_detail, send, sse_events, start_conversation
from test_tool_turns import forge, forge_steps

from bungalow import turns


@pytest.fixture
def fake_openai() -> GatedFake:
    return GatedFake(models=["test-model"])


async def autosave(client: httpx.AsyncClient, conversation_id: str, text: str) -> None:
    response = await client.put(
        f"/api/conversations/{conversation_id}/draft",
        json={"draft": text},
        headers=as_user("alice"),
    )
    assert response.status_code == 200


async def test_an_edit_after_the_last_autosave_still_clears(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    cid = await start_conversation(client)
    await autosave(client, cid, "hello wrld")
    fake_openai.script_stream(["ok"])
    response = await send(client, cid, "hello world", draft_seen="hello wrld")
    assert response.status_code == 201
    assert (await get_detail(client, cid))["draft"] is None

    # "hello?" autosaved, then replaced wholesale by "again".
    await autosave(client, cid, "hello?")
    fake_openai.script_stream(["ok"])
    response = await send(client, cid, "again", draft_seen="hello?")
    assert response.status_code == 201
    assert (await get_detail(client, cid))["draft"] is None

    # Control: without draft_seen the stale autosave stays, as before.
    await autosave(client, cid, "hello wrld")
    fake_openai.script_stream(["ok"])
    response = await send(client, cid, "hello world")
    assert response.status_code == 201
    assert (await get_detail(client, cid))["draft"] == "hello wrld"


async def test_another_devices_draft_is_kept(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    cid = await start_conversation(client)
    # This device last saved "hello"; the laptop has since saved its own.
    await autosave(client, cid, "typed on the laptop")
    fake_openai.script_stream(["ok"])
    response = await send(client, cid, "hello there", draft_seen="hello")
    assert response.status_code == 201
    assert (await get_detail(client, cid))["draft"] == "typed on the laptop"


async def test_a_failed_send_after_an_edit_is_not_doubled(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    cid = await start_conversation(client)
    await autosave(client, cid, "hello wrld")
    fake_openai.script_stream(["par", "tial"], disconnect_after=2)
    response = await send(client, cid, "hello world", stream=True, draft_seen="hello wrld")
    events = sse_events(response.text)
    assert events[-1]["type"] == "error"
    assert events[-1]["draft"] == "hello world"
    assert (await get_detail(client, cid))["draft"] == "hello world"

    # Buffered, an upstream that refuses outright.
    await autosave(client, cid, "hello wrld")
    fake_openai.fail_status = 503
    response = await send(client, cid, "hello world", draft_seen="hello wrld")
    assert response.status_code == 502
    assert (await get_detail(client, cid))["draft"] == "hello world"


async def test_a_stopped_send_after_an_edit_is_not_doubled(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    await seed_model(app)
    cid = await start_conversation(client)
    await autosave(client, cid, "hello wrld")
    fake_openai.gate_after = 2
    fake_openai.script_stream(["Hel", "lo"])
    task = asyncio.create_task(
        send(client, cid, "hello world", stream=True, draft_seen="hello wrld")
    )
    try:
        await first_delta_buffered(cid)
        assert (await cancel(client, cid)).status_code == 200
    finally:
        fake_openai.gate.set()
    events = sse_events((await task).text)
    assert events[-1]["type"] == "cancelled"
    assert (await get_detail(client, cid))["draft"] == "hello world"


async def crash_left(app: FastAPI, client: httpx.AsyncClient, autosaved: str) -> str:
    """A chat whose last turn ("half") a crash left unfinished, with the
    next message's autosave stored: the next send's sweep merges them."""
    await seed_model(app)
    cid = await start_conversation(client)
    await forge(app, cid, "u-half", "user", "u-half", content="half", created_at="9999")
    await forge_steps(app, cid, "u-half")
    await autosave(client, cid, autosaved)
    return cid


async def test_crash_left_text_is_not_doubled_when_the_send_fails(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    cid = await crash_left(app, client, "next")
    fake_openai.script_stream(["x"], disconnect_after=1)
    response = await send(client, cid, "next", stream=True, draft_seen="next")
    events = sse_events(response.text)
    assert events[-1]["type"] == "error"
    draft = (await get_detail(client, cid))["draft"]
    # The rollback's merge: the returned message first, the swept text after.
    assert draft == "next\nhalf"
    assert draft.count("next") == 1


async def test_crash_left_tail_named_by_draft_seen_is_stripped(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    # The autosave "nxt" is no prefix of "next": only draft_seen names it.
    cid = await crash_left(app, client, "nxt")
    fake_openai.script_stream(["ok"])
    response = await send(client, cid, "next", stream=True, draft_seen="nxt")
    assert sse_events(response.text)[-1]["type"] == "done"
    assert (await get_detail(client, cid))["draft"] == "half"


async def test_crash_left_another_devices_tail_is_kept(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    cid = await crash_left(app, client, "the laptop's text")
    fake_openai.script_stream(["ok"])
    response = await send(client, cid, "next", stream=True, draft_seen="nxt")
    assert sse_events(response.text)[-1]["type"] == "done"
    assert (await get_detail(client, cid))["draft"] == "half\nthe laptop's text"


def test_unclaimed_draft_rule() -> None:
    rule = turns.unclaimed_draft
    assert rule(None, "x") is None
    assert rule(" hel\n", "hello") is None
    assert rule("hello wrld", "hello world") == "hello wrld"
    assert rule("hello wrld", "hello world", seen="hello wrld") is None
    assert rule("other", "hello", seen="hello") == "other"
    assert rule("half\nnext", "next", swept="half") == "half"
    assert rule("half\nnxt", "next", seen="nxt", swept="half") == "half"
    assert rule("half\nnxt", "next", swept="half") == "half\nnxt"
    assert rule("half\nother", "next", seen="nxt", swept="half") == "half\nother"
    assert rule("a\nb\nline1\nline2", "line1\nline2 more", swept="a\nb") == "a\nb"


def test_draft_seen_is_bounded_like_a_draft() -> None:
    from pydantic import ValidationError

    from bungalow.routes.conversations import DRAFT_MAX_CHARS, MessageSend

    MessageSend(content="x", draft_seen="d" * DRAFT_MAX_CHARS)
    with pytest.raises(ValidationError):
        MessageSend(content="x", draft_seen="d" * (DRAFT_MAX_CHARS + 1))
    with pytest.raises(ValidationError):
        MessageSend(content="x", draft_seen=5)  # type: ignore[arg-type]


async def test_a_send_that_takes_nothing_from_the_composer_keeps_the_draft(
    app: FastAPI, client: httpx.AsyncClient, fake_openai: GatedFake
) -> None:
    """Answer and Send now (``keep_draft``): the text typed stays, there and
    in the stored draft, whatever ``draft_seen`` or the content would claim."""
    await seed_model(app)
    cid = await start_conversation(client)
    await autosave(client, cid, "kept words")
    fake_openai.script_stream(["ok"])
    response = await send(
        client, cid, "kept words and more", draft_seen="kept words", keep_draft=True
    )
    assert response.status_code == 201
    assert (await get_detail(client, cid))["draft"] == "kept words"
    fake_openai.script_stream(["ok"])
    response = await send(client, cid, "kept words and more", draft_seen="kept words")
    assert response.status_code == 201
    assert (await get_detail(client, cid))["draft"] is None  # control


@pytest.mark.parametrize(
    ("stored", "left"),
    [
        (None, None),
        ("go", None),
        ("go\nmine", "mine"),
        ("back\ngo", "back"),
        ("back\ngo\nmine", "back\nmine"),
        ("going\nmine", "going\nmine"),
        ("let's go", "let's go"),
        ("go\nx\ngo", "x\ngo"),
    ],
)
def test_a_message_is_taken_out_of_the_draft_as_whole_lines(
    stored: str | None, left: str | None
) -> None:
    assert turns.without_text(stored, "go") == left
    assert turns.holds_text(stored, "go") is (stored != left)
