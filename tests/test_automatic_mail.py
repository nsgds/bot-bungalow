"""What starts an automatic turn and what it carries, on a store of its own
(``mail.ready``, ``mail.auto_plan``, the guarded claim, the give-up, the
charge and refund, the pauses): a chat's request goes before a re-run, a
re-run for a waiting question before carrying on; a request turn carries
its one question and never another's closing pieces or any answer; nothing
held, paused or in flight dispatches; a chain is charged once per turn and
refunded to the same; the startup pause and belt."""

from pathlib import Path

import pytest
from mail_fixtures import (
    answer_row,
    assert_no_stranded_mail,
    fresh_db,
    land,
    new_chat,
    new_project,
    send_note,
    send_request,
    start_turn,
    states,
    take_up,
)

from bungalow import mail


@pytest.fixture
async def db(tmp_path: Path):
    conn = await fresh_db(tmp_path)
    try:
        yield conn
        await assert_no_stranded_mail(conn)
    finally:
        await conn.close()


async def four(db) -> tuple[str, str, str, str]:
    project = await new_project(db)
    return (
        await new_chat(db, project, "Planner"),
        await new_chat(db, project, "Researcher"),
        await new_chat(db, project, "Critic"),
        await new_chat(db, project, "Scribe"),
    )


async def test_a_request_goes_before_a_rerun_and_carries_no_closing_piece_or_answer(db) -> None:
    planner, researcher, critic, scribe = await four(db)
    first, _ = await send_request(db, planner, researcher, "First?")
    # Researcher takes it up by hand and asks Critic while answering it.
    turn, _, planned = await take_up(db, researcher, [first.id])
    sub, _ = await send_request(
        db, researcher, critic, "Sub?", turn=turn, targets=planned.target_ids
    )
    # Critic answers the sub-question: a closing piece of the first one.
    answering, _, critic_plan = await take_up(db, critic, [sub.id])
    await land(db, critic, answering, targets=critic_plan.target_ids, content="Sub answer.")
    # Scribe asks Researcher something else, and sends it a note.
    second, _ = await send_request(db, scribe, researcher, "Second?")
    await send_note(db, scribe, researcher, "By the way.")
    (item,) = [i for i in await mail.ready(db) if i.chat == researcher]
    assert (item.dispatching, item.target) == (second.id, second.id)
    auto = await mail.auto_plan(db, researcher, second.id, owner_uid="alice")
    assert [p.id for p in auto.plan.pieces] == [second.id]
    assert [p.kind for p in auto.plan.riding] == ["note"]
    assert (auto.work, auto.for_chat["id"]) == (mail.ANSWERING, scribe)
    # Once the request is taken, the waiting question's re-run is next.
    await db.execute("UPDATE mail SET state = 'dismissed' WHERE id = ?", (second.id,))
    await db.commit()
    (item,) = [i for i in await mail.ready(db) if i.chat == researcher]
    assert item.target == first.id and item.dispatching != first.id
    rerun = await mail.auto_plan(db, researcher, item.dispatching, owner_uid="alice")
    assert rerun.target is not None and rerun.target.id == first.id
    kinds = sorted(p.kind for p in rerun.plan.pieces)
    assert kinds == ["answer", "notice"]  # the sub answer, and a reminder of the question
    assert (rerun.work, rerun.for_chat["id"]) == (mail.ANSWERING, planner)


async def test_held_paused_and_in_flight_pieces_never_dispatch(db) -> None:
    planner, researcher, critic, _ = await four(db)
    asked, _ = await send_request(db, planner, researcher, "Q?")
    assert [i.dispatching for i in await mail.ready(db)] == [asked.id]
    await db.execute("UPDATE mail SET hold = 'returned' WHERE id = ?", (asked.id,))
    await db.commit()
    assert await mail.ready(db) == []
    await db.execute("UPDATE mail SET hold = NULL WHERE id = ?", (asked.id,))
    await db.execute("UPDATE mail_chains SET paused = 'budget'")
    await db.commit()
    assert await mail.ready(db) == []
    await db.execute("UPDATE mail_chains SET paused = NULL")
    await db.execute("UPDATE projects SET auto_paused = 'stopped'")
    await db.commit()
    assert await mail.ready(db) == []
    await db.execute("UPDATE projects SET auto_paused = NULL")
    await db.commit()
    # A closing piece of a question whose answering turn is running now.
    turn, _, planned = await take_up(db, researcher, [asked.id])
    sub, _ = await send_request(
        db, researcher, critic, "Sub?", turn=turn, targets=planned.target_ids, landing=False
    )
    await db.execute(
        "UPDATE mail SET state = 'queued', queued_at = '2' WHERE id = ?", (sub.id,)
    )
    await db.commit()
    answering, _, critic_plan = await take_up(db, critic, [sub.id])
    await land(db, critic, answering, targets=critic_plan.target_ids)
    assert [i.chat for i in await mail.ready(db)] == []  # Researcher's turn still carries it
    await land(db, researcher, turn, targets=planned.target_ids)
    assert [i.chat for i in await mail.ready(db)] == [researcher]


async def test_a_note_or_an_ordinary_notice_starts_nothing(db) -> None:
    planner, researcher, _, _ = await four(db)
    await send_note(db, planner, researcher, "Just so you know.")
    asked, _ = await send_request(db, researcher, planner, "Q?")
    done, _ = await mail.dismiss(db, asked.id, "alice")
    await db.commit()
    assert done
    # The dismissal notice to Researcher closes nothing it is answering.
    assert await mail.ready(db) == []


async def test_a_failure_notice_starts_its_askers_rerun(db) -> None:
    planner, researcher, _, _ = await four(db)
    asked, _ = await send_request(db, planner, researcher, "Q?")
    await db.execute("BEGIN IMMEDIATE")
    notices = await mail.give_up(
        db, researcher, dispatching=asked.id, targets=[asked.id], code="stopped"
    )
    await db.commit()
    assert len(notices) == 1
    (item,) = await mail.ready(db)
    assert (item.chat, item.dispatching, item.target) == (planner, notices[0], None)
    auto = await mail.auto_plan(db, planner, notices[0], owner_uid="alice")
    assert auto.work == mail.CONTINUING and auto.for_chat["title"] == "Researcher"
    assert await states(db, asked.id) == ["queued"]
    (held,) = await mail.requests_waiting(db, researcher)
    assert held.hold == "failed:stopped"


async def test_a_turn_is_charged_once_to_its_chains_and_refunded_to_the_same(db) -> None:
    planner, researcher, _, _ = await four(db)
    asked, _ = await send_request(db, planner, researcher, "Q?")
    chain = await _chain_of(db, asked.id)
    turn = await start_turn(db, researcher, "")
    await db.execute(
        "UPDATE messages SET origin = 'auto', chain_id = ? WHERE id = ?", (chain, turn)
    )
    await db.commit()
    await db.execute("BEGIN IMMEDIATE")
    assert await mail.claim_dispatching(db, researcher, turn, asked.id)
    await db.commit()
    await answer_row(db, researcher, turn, "A.")
    await db.execute("BEGIN IMMEDIATE")
    await mail.land_turn(db, researcher, turn, targets=[asked.id], chain=chain)
    charged, paused = await mail.charge(db, researcher, turn, owner_uid="alice")
    await db.commit()
    assert (charged, paused) == ([chain], [])
    assert await _counts(db, chain) == [(1, 1)]
    # The answer joined the dispatching piece's chain.
    cursor = await db.execute("SELECT chain_id FROM mail WHERE kind = 'answer'")
    assert [row[0] for row in await cursor.fetchall()] == [chain]
    await db.execute("BEGIN IMMEDIATE")
    assert await mail.refund(db, researcher, turn, owner_uid="alice") == [chain]
    await db.commit()
    assert await _counts(db, chain) == [(0, 0)]
    await db.execute("DELETE FROM messages WHERE turn_id = ?", (turn,))
    await db.execute("UPDATE mail SET state = 'withdrawn' WHERE state = 'queued'")
    await db.commit()


async def _chain_of(db, mail_id: str) -> str:
    cursor = await db.execute("SELECT chain_id FROM mail WHERE id = ?", (mail_id,))
    return (await cursor.fetchone())[0]


async def _counts(db, chain_id: str) -> list[tuple[int, int]]:
    cursor = await db.execute("SELECT used, requests FROM mail_chains WHERE id = ?", (chain_id,))
    return [(row[0], row[1]) for row in await cursor.fetchall()]


async def test_startup_pauses_what_waits_and_withdraws_what_can_never_land(db) -> None:
    planner, researcher, _, _ = await four(db)
    await send_request(db, planner, researcher, "Q?")
    orphan, _ = await send_note(db, planner, researcher, "never landed", landing=False)
    await db.execute("UPDATE mail SET sender_turn_id = 'gone' WHERE id = ?", (orphan.id,))
    paused = await mail.pause_waiting(db, "restart")
    withdrawn = await mail.withdraw_orphaned(db)
    await db.commit()
    assert len(paused) == 1 and withdrawn == [orphan.id]
    assert await mail.ready(db) == []
