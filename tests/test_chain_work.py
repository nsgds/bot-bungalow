"""``mail.chains_with_work``: which armed chains keep their key (E3 C-2)."""

from pathlib import Path

import pytest
from mail_fixtures import fresh_db, new_chat, new_project, send_note, send_request, take_up

from bungalow import mail


@pytest.fixture
async def db(tmp_path: Path):
    conn = await fresh_db(tmp_path)
    try:
        yield conn
    finally:
        await conn.close()


async def chain_of(db, mail_id: str) -> str:
    async with db.execute("SELECT chain_id FROM mail WHERE id = ?", (mail_id,)) as cursor:
        (found,) = await cursor.fetchone()
    assert found is not None
    return found


async def test_a_queued_request_is_work_a_note_left_alone_is_not(db) -> None:
    project = await new_project(db)
    planner = await new_chat(db, project, "Planner")
    researcher = await new_chat(db, project, "Researcher")
    asked, _ = await send_request(db, planner, researcher, "Q?")
    chain = await chain_of(db, asked.id)
    assert await mail.chains_with_work(db, [chain]) == {chain}
    # What an automatic turn of the chain sent: a note, which starts nothing.
    noted, _ = await send_note(db, researcher, planner, "FYI.")
    await db.execute("UPDATE mail SET chain_id = ? WHERE id = ?", (chain, noted.id))
    await db.execute("UPDATE mail SET state = 'answered' WHERE id = ?", (asked.id,))
    await db.commit()
    assert await mail.chains_with_work(db, [chain]) == set()


async def test_a_running_turn_is_work_until_it_lands(db) -> None:
    project = await new_project(db)
    planner = await new_chat(db, project, "Planner")
    researcher = await new_chat(db, project, "Researcher")
    critic = await new_chat(db, project, "Critic")
    asked, _ = await send_request(db, planner, researcher, "Q?")
    chain = await chain_of(db, asked.id)
    turn, _, planned = await take_up(db, researcher, [asked.id])
    assert await mail.ready(db) == []
    assert await mail.chains_with_work(db, [chain]) == {chain}
    await send_request(
        db, researcher, critic, "Sub?", turn=turn, targets=planned.target_ids, landing=False
    )
    assert await mail.chains_with_work(db, [chain]) == {chain}


async def test_held_paused_stopped_and_unknown(db) -> None:
    project = await new_project(db)
    planner = await new_chat(db, project, "Planner")
    researcher = await new_chat(db, project, "Researcher")
    asked, _ = await send_request(db, planner, researcher, "Q?")
    chain = await chain_of(db, asked.id)
    await db.execute("UPDATE mail SET hold = 'failed:stopped' WHERE id = ?", (asked.id,))
    await db.commit()
    assert await mail.chains_with_work(db, [chain]) == set()
    await db.execute("UPDATE mail SET hold = NULL WHERE id = ?", (asked.id,))
    await db.execute("UPDATE mail_chains SET paused = 'key'")
    await db.commit()
    assert await mail.chains_with_work(db, [chain]) == set()
    await db.execute("UPDATE mail_chains SET paused = NULL")
    await db.execute("UPDATE projects SET auto_paused = 'stopped'")
    await db.commit()
    assert await mail.chains_with_work(db, [chain]) == set()
    assert await mail.chains_with_work(db, ["not-landed-yet"]) == {"not-landed-yet"}
    assert await mail.chains_with_work(db, []) == set()


async def test_every_question_waiting_for_one_chat_is_work_not_only_the_next(db) -> None:
    project = await new_project(db)
    critic = await new_chat(db, project, "Critic")
    chains = []
    for name in ("Planner", "Researcher", "Writer"):
        chat = await new_chat(db, project, name)
        asked, _ = await send_request(db, chat, critic, f"{name}?")
        chains.append(await chain_of(db, asked.id))
    assert len(await mail.ready(db)) == 1
    assert await mail.chains_with_work(db, chains) == set(chains)
    assert await mail.chains_waiting(db, project_id=project) == set(chains)
    assert await mail.chains_waiting(db, project_id="another") == set()


@pytest.mark.parametrize("reason", mail.PAUSES)
async def test_a_paused_chain_is_never_named_whatever_paused_it(db, reason: str) -> None:
    project = await new_project(db)
    planner = await new_chat(db, project, "Planner")
    critic = await new_chat(db, project, "Critic")
    paused, _ = await send_request(db, planner, critic, "One?")
    chain = await chain_of(db, paused.id)
    await db.execute("UPDATE mail_chains SET paused = ? WHERE id = ?", (reason, chain))
    asked, _ = await send_request(db, await new_chat(db, project, "Writer"), critic, "Two?")
    await db.commit()
    assert await mail.chains_waiting(db, project_id=project) == {await chain_of(db, asked.id)}


async def test_the_reminder_names_the_questions_that_were_stopped(db) -> None:
    project = await new_project(db)
    planner = await new_chat(db, project, "Planner")
    researcher = await new_chat(db, project, "Researcher")
    outer, _ = await send_request(db, planner, researcher, "Q?")
    turn, _, planned = await take_up(db, researcher, [outer.id])
    numbers = []
    for name in ("Critic", "Scribe", "Editor"):
        sub, _ = await send_request(
            db,
            researcher,
            await new_chat(db, project, name),
            f"{name}?",
            turn=turn,
            targets=planned.target_ids,
            landing=False,
        )
        numbers.append(sub.number)
    await db.execute("UPDATE mail SET state = 'read' WHERE id = ?", (outer.id,))
    await db.execute("UPDATE mail SET state = 'queued' WHERE state = 'pending'")
    assert await mail.unanswered(db, outer.id) == []
    said = []
    for count in range(1, 4):
        await db.execute(
            "UPDATE mail SET hold = 'returned' WHERE number = ?", (numbers[count - 1],)
        )
        held = await mail.unanswered(db, outer.id)
        assert held == numbers[:count]
        (piece,) = [
            p for p in (await mail.plan(db, researcher, [outer.id], owner_uid="alice")).pieces
        ]
        said.append(mail.label(piece))
    a, b, c = numbers
    assert f"Your own request R{a} got no answer: the user stopped it" in said[0]
    assert f"Your own requests R{a} and R{b} got no answer: the user stopped them" in said[1]
    assert f"Your own requests R{a}, R{b} and R{c} got no answer" in said[2]
    # As stored, the same bytes; the app's words and numbers alone.
    stored = await mail.remind(db, researcher, outer.id, restate=False)
    (kept,) = await mail._pieces(db, "SELECT * FROM mail WHERE id = ?", (stored,))
    assert mail.label(kept) == said[2]
    assert "Critic" not in said[2]
