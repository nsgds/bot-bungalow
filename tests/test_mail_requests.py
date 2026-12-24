"""Requests between a project's chats on a tmp_path database, as the
landing and the user's clicks drive them: a request stored as one and
recorded against the sending turn's targets; what a user turn carries and
targets (``plan``: a queued request, or the closing pieces of one it is
answering — one too long left out, saying so — and a reminder of that
one, restating it when summarized away) and the line asking for the
answer when nothing was typed; the
answering rule in ``land_turn`` — only a turn that targets a request
answers it, once its sub-requests are closed and every closing piece is
seen — with the design's worked cases (a round trip, a nested question,
two chats asking each other, an unrelated message, a sub-request answered
mid-turn, dismissed or its chat deleted); answers as mail with their
stand-ins; chains; Dismiss and deletion notices; taking turns back; the
rendered labels; and the reads behind the recipient chat, the project page
and the delete confirm. Every state change a scenario makes is a row of the
transition table, and every scenario ends on the invariant: no stranded
delivered mail."""

from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from mail_fixtures import (
    assert_no_stranded_mail,
    carry,
    fresh_db,
    land,
    new_chat,
    new_project,
    now,
    send_note,
    send_request,
    start_turn,
    step_row,
    take_up,
)

from bungalow import mail, turns
from bungalow.upstream import result_tokens

WJ = "\u2060"


def reachable(kind: str, frm: str | None, to: str) -> bool:
    """Whether the transition table leads ``kind`` from ``frm`` (None: its
    creation) to ``to`` in one or more of its rows."""
    frontier, seen = [frm], set()
    while frontier:
        at = frontier.pop()
        for t in mail.TRANSITIONS:
            if t.frm == at and kind in t.kinds and t.part in {"A", "B", "D"} and t.to not in seen:
                if t.to == to:
                    return True
                seen.add(t.to)
                frontier.append(t.to)
    return False


class Tracker:
    """Every mail row's ``(kind, state)`` between checks: each change seen
    must be a path through the transition table's rows of the parts built
    (a new row: from its creation)."""

    def __init__(self, conn) -> None:
        self.conn = conn
        self.last: dict[str, tuple[str, str]] = {}

    async def check(self) -> None:
        cursor = await self.conn.execute("SELECT id, kind, state FROM mail")
        current = {row["id"]: (row["kind"], row["state"]) for row in await cursor.fetchall()}
        for mail_id, (kind, state) in current.items():
            before = self.last.get(mail_id)
            frm = before[1] if before else None
            if frm != state:
                assert reachable(kind, frm, state), (mail_id, kind, frm, state)
        self.last = current


def test_the_tracker_refuses_what_the_table_has_no_path_for() -> None:
    assert reachable("request", None, "answered")
    assert reachable("answer", None, "read")
    assert not reachable("note", None, "answered")
    assert reachable("answer", "read", "queued")  # its carrying turn undone
    assert not reachable("notice", None, "pending")
    assert not reachable("request", "withdrawn", "answered")  # withdrawn is the end


@pytest.fixture
def running() -> set[str]:
    return set()


@pytest.fixture
async def db(tmp_path: Path, running: set[str]):
    conn = await fresh_db(tmp_path)
    try:
        yield conn
        await assert_no_stranded_mail(conn, running=tuple(running))
    finally:
        await conn.close()


@pytest.fixture
async def tracked(db):
    """The database with a ``Tracker`` asked after the test too."""
    tracker = Tracker(db)
    yield db, tracker
    await tracker.check()


async def chats(db, *titles: str, uid: str = "alice") -> tuple[str, list[str]]:
    project = await new_project(db, uid)
    return project, [await new_chat(db, project, title, uid) for title in titles]


async def row(db, mail_id: str) -> dict:
    cursor = await db.execute("SELECT * FROM mail WHERE id = ?", (mail_id,))
    found = await cursor.fetchone()
    assert found is not None, mail_id
    return dict(found)


async def state(db, mail_id: str) -> str:
    return (await row(db, mail_id))["state"]


async def answers_to(db, request_id: str) -> list[dict]:
    cursor = await db.execute(
        "SELECT * FROM mail WHERE request_id = ? AND kind = 'answer' ORDER BY number",
        (request_id,),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def notices_about(db, request_id: str) -> list[dict]:
    cursor = await db.execute(
        "SELECT * FROM mail WHERE request_id = ? AND kind = 'notice' ORDER BY number",
        (request_id,),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def waits(db) -> set[tuple[str, str]]:
    cursor = await db.execute("SELECT request_id, sub_id FROM mail_waits")
    return {(r[0], r[1]) for r in await cursor.fetchall()}


async def chain(db, chain_id: str | None) -> dict:
    assert chain_id is not None
    cursor = await db.execute("SELECT * FROM mail_chains WHERE id = ?", (chain_id,))
    return dict(await cursor.fetchone())


async def answer_turn(
    db, chat: str, carry_ids=(), content: str = "", reply: str | None = "the answer"
) -> tuple[str, mail.Landed]:
    """A user turn in ``chat`` carrying ``carry_ids``, landed with
    ``reply`` as its answer row and the plan's targets."""
    start, _, planned = await take_up(db, chat, carry_ids, content)
    return start, await land(db, chat, start, targets=planned.target_ids, content=reply)


# --- storing a request ----------------------------------------------------------


async def test_a_request_is_stored_as_one_and_waits_on_nothing_by_itself(tracked) -> None:
    db, tracker = tracked
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, turn = await send_request(db, planner, researcher, "Which beans?", landing=False)
    await tracker.check()
    stored = await row(db, asked.id)
    assert (stored["kind"], stored["state"], stored["asked"]) == ("request", "pending", None)
    assert await waits(db) == set()
    landed = await land(db, planner, turn)
    await tracker.check()
    assert landed.queued == [asked.id] and landed.chain is not None
    assert (await row(db, asked.id))["chain_id"] == landed.chain
    # A request never rides a turn not started for it.
    assert await mail.waiting(db, researcher) == []
    assert [p.id for p in await mail.requests_waiting(db, researcher)] == [asked.id]


async def test_a_request_is_recorded_against_the_sending_turns_targets_only(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    other = await new_chat(db, await new_project(db, name="Orchard"), "Else")
    asked, _ = await send_request(db, planner, researcher)
    elsewhere, _ = await send_request(db, planner, critic)
    note, _ = await send_note(db, planner, researcher)
    turn, _, planned = await take_up(db, researcher, [asked.id])
    assert planned.target_ids == [asked.id]
    bogus = [asked.id, elsewhere.id, note.id, "nope", other]
    sub, _ = await send_request(
        db, researcher, critic, "Check it", turn=turn, targets=bogus, landing=False
    )
    plain, _ = await send_note(db, researcher, critic, turn=turn, targets=bogus, landing=False)
    # Only a request addressed to the sender is a target; a note waits on nothing.
    assert await waits(db) == {(asked.id, sub.id)}
    await land(db, researcher, turn, targets=planned.target_ids)
    assert await state(db, asked.id) == "read" and await state(db, plain.id) == "queued"


async def test_insert_pending_refuses_what_a_call_cannot_send(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    turn = await start_turn(db, planner)
    step = await step_row(db, planner, turn)
    fields = {
        "owner_uid": "alice",
        "sender_id": planner,
        "recipient_id": researcher,
        "text": "x",
        "sender_turn_id": turn,
        "sender_message_id": step,
        "call_id": "c",
    }
    await db.execute("BEGIN IMMEDIATE")
    for bad in ({"kind": "answer"}, {"kind": "notice"}, {"kind": "request", "asked": True}):
        with pytest.raises(ValueError):
            await mail.insert_pending(db, **fields, **bad)
    await db.rollback()


async def test_a_note_sent_asking_before_requests_is_never_answerable(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    old, _ = await send_note(db, planner, researcher, "answer me", asked=True)
    with pytest.raises(mail.CarryRefused) as refused:
        await mail.plan(db, researcher, [old.id], owner_uid="alice")
    assert refused.value.code == "not_a_request"
    # It rides as the note it is, and landing that turn answers nothing.
    start, claimed = await carry(db, researcher)
    assert claimed == [old.id]
    landed = await land(db, researcher, start, targets=[old.id])
    assert landed.answered == [] and await state(db, old.id) == "read"
    assert await answers_to(db, old.id) == []


# --- the answering rule: the worked cases ---------------------------------------


async def test_a_round_trip_answered_by_the_recipients_first_turn(tracked) -> None:
    db, tracker = tracked
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, _ = await send_request(db, planner, researcher, "Which beans?")
    await tracker.check()
    start, landed = await answer_turn(db, researcher, [asked.id], reply="Runner beans.")
    await tracker.check()
    assert landed.answered == [asked.id] and len(landed.answers) == 1
    stored = await row(db, asked.id)
    assert (stored["state"], stored["delivered_in_message_id"]) == ("answered", start)
    assert stored["closed_at"] is not None
    (answer,) = await answers_to(db, asked.id)
    assert answer["id"] == landed.answers[0]
    assert (answer["state"], answer["text"], answer["request_number"]) == (
        "queued",
        "Runner beans.",
        stored["number"],
    )
    assert (answer["sender_id"], answer["sender_title"], answer["recipient_id"]) == (
        researcher,
        "Researcher",
        planner,
    )
    assert answer["sender_turn_id"] == start and answer["chain_id"] == landed.chain
    # The answer is ordinary mail at the asker: it rides the next send.
    assert [p.id for p in await mail.waiting(db, planner)] == [answer["id"]]
    back, claimed = await carry(db, planner)
    assert claimed == [answer["id"]]
    await land(db, planner, back)
    await tracker.check()
    assert await state(db, answer["id"]) == "read"


async def test_a_nested_question_answers_once_the_sub_answer_is_carried_with_it(tracked) -> None:
    db, tracker = tracked
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asked, _ = await send_request(db, planner, researcher, "Is the plan sound?")
    first, _, planned = await take_up(db, researcher, [asked.id])
    sub, _ = await send_request(
        db, researcher, critic, "Check the soil", turn=first, targets=planned.target_ids,
        landing=False,
    )
    landed = await land(db, researcher, first, targets=planned.target_ids)
    await tracker.check()
    assert landed.answered == [] and landed.waiting == [asked.id]
    assert await state(db, asked.id) == "read" and await waits(db) == {(asked.id, sub.id)}
    assert (await mail.open_subs(db, [asked.id]))[asked.id][0].id == sub.id
    # The critic answers; its answer is a closing piece of the waiting question.
    _, critic_landed = await answer_turn(db, critic, [sub.id], reply="Soil is fine.")
    (sub_answer,) = critic_landed.answers
    assert await mail.waiting(db, researcher) == []
    (answering,) = await mail.answering(db, researcher)
    assert [p.id for p in answering.closing] == [sub_answer] and answering.answers_now
    # An ordinary message doesn't carry it, and answers nothing.
    plain, claimed = await carry(db, researcher, "unrelated")
    assert claimed == []
    await land(db, researcher, plain)
    assert await state(db, asked.id) == "read" and await state(db, sub_answer) == "queued"
    # Send now on the "answers have arrived" line: a turn targeting it.
    again, landed = await answer_turn(db, researcher, [asked.id], reply="Sound.")
    await tracker.check()
    assert landed.answered == [asked.id]
    assert await state(db, sub_answer) == "read"
    (answer,) = await answers_to(db, asked.id)
    assert (answer["text"], answer["recipient_id"]) == ("Sound.", planner)
    # Only the pieces of that turn are linked there; the question stays with its first.
    assert (await row(db, asked.id))["delivered_in_message_id"] == first
    assert (await row(db, sub_answer))["delivered_in_message_id"] == again


async def test_two_chats_asking_each_other_end_in_four_generations(tracked) -> None:
    db, tracker = tracked
    _, (a, b) = await chats(db, "Alpha", "Beta")
    generations = 0
    first, _ = await send_request(db, a, b, "What do you need?")  # A's turn
    generations += 1
    b_turn, _, planned = await take_up(db, b, [first.id])  # B answers by asking A back
    back, _ = await send_request(
        db, b, a, "What is it for?", turn=b_turn, targets=planned.target_ids, landing=False
    )
    await land(db, b, b_turn, targets=planned.target_ids)
    generations += 1
    assert await state(db, first.id) == "read"
    _, landed = await answer_turn(db, a, [back.id], reply="For the garden.")  # A answers
    generations += 1
    assert landed.answered == [back.id]
    # A's own question doesn't hold its answer back: A's turn targeted only B's.
    assert await state(db, first.id) == "read"
    _, landed = await answer_turn(db, b, [first.id], reply="Seeds.")  # B finishes
    generations += 1
    await tracker.check()
    assert landed.answered == [first.id] and generations == 4
    assert [p.kind for p in await mail.waiting(db, a)] == ["answer"]


async def test_an_unrelated_message_never_answers_even_with_everything_settled(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asked, _ = await send_request(db, planner, researcher)
    first, _, planned = await take_up(db, researcher, [asked.id])
    sub, _ = await send_request(
        db, researcher, critic, turn=first, targets=planned.target_ids, landing=False
    )
    await land(db, researcher, first, targets=planned.target_ids)
    _, critic_landed = await answer_turn(db, critic, [sub.id])
    # The user turns the answer away: seen, and nothing left open.
    done, _ = await mail.dismiss(db, critic_landed.answers[0], "alice")
    await db.commit()
    assert done
    (answering,) = await mail.answering(db, researcher)
    assert answering.closing == [] and answering.open == []
    _, landed = await answer_turn(db, researcher, [], content="What's for lunch?")
    assert landed.answered == [] and await state(db, asked.id) == "read"
    # Carrying it, with nothing to carry, answers it.
    _, landed = await answer_turn(db, researcher, [asked.id], reply="Go ahead.")
    assert landed.answered == [asked.id]


async def test_a_sub_answer_arriving_mid_turn_leaves_the_question_waiting(tracked) -> None:
    db, tracker = tracked
    _, (planner, researcher, critic, scribe) = await chats(
        db, "Planner", "Researcher", "Critic", "Scribe"
    )
    asked, _ = await send_request(db, planner, researcher)
    first, _, planned = await take_up(db, researcher, [asked.id])
    targets = planned.target_ids
    one, _ = await send_request(db, researcher, critic, turn=first, targets=targets, landing=False)
    two, _ = await send_request(db, researcher, scribe, turn=first, targets=targets, landing=False)
    await land(db, researcher, first, targets=targets)
    _, critic_landed = await answer_turn(db, critic, [one.id])
    # Send now with the critic's answer; the scribe answers while it runs.
    again, _, planned = await take_up(db, researcher, [asked.id])
    pointer, *arrived = planned.pieces
    assert (pointer.reminder, pointer.text, pointer.request_id) == (True, "", asked.id)
    assert [p.id for p in arrived] == critic_landed.answers
    _, scribe_landed = await answer_turn(db, scribe, [two.id])
    landed = await land(db, researcher, again, targets=planned.target_ids)
    await tracker.check()
    assert landed.answered == [] and landed.waiting == [asked.id]
    assert await state(db, scribe_landed.answers[0]) == "queued"
    # The answer that came in is what the next turn for it carries.
    _, landed = await answer_turn(db, researcher, [asked.id])
    assert landed.answered == [asked.id]


async def test_a_sub_request_sent_outside_the_answer_does_not_hold_it(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asked, _ = await send_request(db, planner, researcher)
    elsewhere, _ = await send_request(db, researcher, critic, "unrelated")  # no targets
    assert await waits(db) == set() and await state(db, elsewhere.id) == "queued"
    _, landed = await answer_turn(db, researcher, [asked.id])
    assert landed.answered == [asked.id]


async def test_a_dismissed_sub_request_lets_the_waiting_question_continue(tracked) -> None:
    db, tracker = tracked
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asked, _ = await send_request(db, planner, researcher)
    first, _, planned = await take_up(db, researcher, [asked.id])
    sub, _ = await send_request(
        db, researcher, critic, turn=first, targets=planned.target_ids, landing=False
    )
    await land(db, researcher, first, targets=planned.target_ids)
    done, dismissed = await mail.dismiss(db, sub.id, "alice")
    await db.commit()
    await tracker.check()
    assert done and dismissed is not None and dismissed.state == "dismissed"
    (notice,) = await notices_about(db, sub.id)
    assert (notice["recipient_id"], notice["reason"], notice["state"]) == (
        researcher,
        "dismissed",
        "queued",
    )
    # A closing piece: it rides only a turn for the question it closes.
    assert await mail.waiting(db, researcher) == []
    _, landed = await answer_turn(db, researcher, [asked.id], reply="Without the critic.")
    assert landed.answered == [asked.id] and await state(db, notice["id"]) == "read"


async def test_a_sub_requests_chat_deleted_lets_the_waiting_question_continue(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asked, _ = await send_request(db, planner, researcher)
    first, _, planned = await take_up(db, researcher, [asked.id])
    sub, _ = await send_request(
        db, researcher, critic, turn=first, targets=planned.target_ids, landing=False
    )
    await land(db, researcher, first, targets=planned.target_ids)
    await db.execute("BEGIN IMMEDIATE")
    await mail.withdraw_deleted_chats(db, "alice", [critic])
    await db.execute("DELETE FROM conversations WHERE id = ?", (critic,))
    await db.commit()
    assert (await row(db, sub.id))["reason"] == "recipient_deleted"
    (notice,) = await notices_about(db, sub.id)
    assert notice["recipient_id"] == researcher
    (answering,) = await mail.answering(db, researcher)
    assert [p.id for p in answering.closing] == [notice["id"]] and answering.answers_now
    _, landed = await answer_turn(db, researcher, [asked.id])
    assert landed.answered == [asked.id]


async def test_a_recipient_deleted_while_the_sending_turn_runs_closes_with_a_notice(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asked, _ = await send_request(db, planner, researcher)
    first, _, planned = await take_up(db, researcher, [asked.id])
    sub, _ = await send_request(
        db, researcher, critic, turn=first, targets=planned.target_ids, landing=False
    )
    # Deleted mid-turn with no delete hook: the landing finds it gone.
    await db.execute("DELETE FROM conversations WHERE id = ?", (critic,))
    await db.commit()
    landed = await land(db, researcher, first, targets=planned.target_ids)
    assert landed.withdrawn == [sub.id] and len(landed.notices) == 1
    notice = await row(db, landed.notices[0])
    assert (notice["kind"], notice["reason"], notice["recipient_id"]) == (
        "notice",
        "recipient_deleted",
        researcher,
    )
    # It still sent a request: the chain is the turn's, the notice's too.
    assert landed.chain is not None and (await chain(db, landed.chain))["started_in"] == first
    assert (await row(db, sub.id))["chain_id"] == landed.chain == notice["chain_id"]
    # The sub-request is closed, but its notice is unseen: the question waits.
    assert landed.waiting == [asked.id]
    _, landed = await answer_turn(db, researcher, [asked.id])
    assert landed.answered == [asked.id]


async def test_answer_together_sends_each_asker_the_same_text(db) -> None:
    _, (planner, critic, researcher) = await chats(db, "Planner", "Critic", "Researcher")
    one, _ = await send_request(db, planner, researcher, "One?")
    two, _ = await send_request(db, critic, researcher, "Two?")
    _, landed = await answer_turn(db, researcher, [one.id, two.id], reply="Both: yes.")
    assert landed.answered == [one.id, two.id]
    answers = [(await answers_to(db, one.id))[0], (await answers_to(db, two.id))[0]]
    assert [a["recipient_id"] for a in answers] == [planner, critic]
    assert {a["text"] for a in answers} == {"Both: yes."}


async def test_a_late_answer_to_a_closed_waiting_request_is_an_ordinary_answer(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asked, _ = await send_request(db, planner, researcher)
    first, _, planned = await take_up(db, researcher, [asked.id])
    sub, _ = await send_request(
        db, researcher, critic, turn=first, targets=planned.target_ids, landing=False
    )
    await land(db, researcher, first, targets=planned.target_ids)
    # The asker goes: the waiting question closes.
    await db.execute("BEGIN IMMEDIATE")
    await mail.withdraw_deleted_chats(db, "alice", [planner])
    await db.execute("DELETE FROM conversations WHERE id = ?", (planner,))
    await db.commit()
    assert (await row(db, asked.id))["reason"] == "sender_deleted"
    _, critic_landed = await answer_turn(db, critic, [sub.id])
    late = critic_landed.answers[0]
    assert [p.id for p in await mail.waiting(db, researcher)] == [late]
    assert await mail.answering(db, researcher) == []


# --- what the answer says --------------------------------------------------------


async def test_the_answer_stand_ins_and_the_clip(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    for reply, expected in (
        ("  \n", "(Researcher finished without writing an answer.)"),
        (
            None,
            (
                "(Researcher stopped at its limit on file changes without writing an answer;"
                " the changes it proposed are kept for the user to apply.)"
            ),
        ),
        ("y" * 64_010, "y" * 64_000 + "\n[…answer clipped at 64,000 characters]"),
    ):
        asked, _ = await send_request(db, planner, researcher)
        _, landed = await answer_turn(db, researcher, [asked.id], reply=reply)
        (answer,) = await answers_to(db, asked.id)
        assert answer["text"] == expected
        assert landed.answered == [asked.id]


async def test_the_answer_goes_in_the_landing_commit_or_not_at_all(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, _ = await send_request(db, planner, researcher)
    start, _, planned = await take_up(db, researcher, [asked.id])
    await db.execute("BEGIN IMMEDIATE")
    await db.execute(
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
        " VALUES (?, ?, 'assistant', 'lost', ?, ?)",
        (uuid4().hex, researcher, now(), start),
    )
    landed = await mail.land_turn(db, researcher, start, targets=planned.target_ids)
    assert landed.answered == [asked.id]
    await db.rollback()  # the landing commit never happened
    assert await state(db, asked.id) == "delivered" and await answers_to(db, asked.id) == []
    cursor = await db.execute("SELECT COUNT(*) FROM mail_chains")
    assert (await cursor.fetchone())[0] == 1  # only the asker's
    landed = await land(db, researcher, start, targets=planned.target_ids, content="kept")
    assert [a["text"] for a in await answers_to(db, asked.id)] == ["kept"]
    # A repeat of the landing in its own commit moves nothing.
    await db.execute("BEGIN IMMEDIATE")
    again = await mail.land_turn(db, researcher, start, targets=planned.target_ids)
    await db.commit()
    assert not again and len(await answers_to(db, asked.id)) == 1


# --- chains ---------------------------------------------------------------------


async def test_chains_start_at_each_user_action_that_asked_or_answered(db) -> None:
    project, (planner, researcher) = await chats(db, "Planner", "Researcher")
    note, _ = await send_note(db, planner, researcher)
    assert (await row(db, note.id))["chain_id"] is None  # a note starts no chain
    cursor = await db.execute("SELECT COUNT(*) FROM mail_chains")
    assert (await cursor.fetchone())[0] == 0
    asking = await start_turn(db, planner, "Plan the [garden]\nbeds, please")
    asked, _ = await send_request(db, planner, researcher, turn=asking)
    asked_chain = (await row(db, asked.id))["chain_id"]
    stored = await chain(db, asked_chain)
    assert stored["first_words"] == "Plan the garden beds, please"
    assert (stored["project_id"], stored["owner_uid"], stored["started_in"]) == (
        project,
        "alice",
        asking,
    )
    cursor = await db.execute("SELECT chain_id FROM messages WHERE id = ?", (asking,))
    assert (await cursor.fetchone())[0] == asked_chain
    # The Answer starts its own chain; its answer belongs to it.
    start, landed = await answer_turn(db, researcher, [asked.id])
    assert landed.chain not in (None, asked_chain)
    assert (await chain(db, landed.chain))["first_words"] == "Answer to Planner's question"
    (answer,) = await answers_to(db, asked.id)
    assert answer["chain_id"] == landed.chain
    cursor = await db.execute("SELECT chain_id FROM messages WHERE id = ?", (start,))
    assert (await cursor.fetchone())[0] == landed.chain
    # Answer with a note: the user's words name it.
    again, _ = await send_request(db, planner, researcher)
    _, landed = await answer_turn(db, researcher, [again.id], content="Short answer: yes")
    assert (await chain(db, landed.chain))["first_words"] == "Short answer: yes"
    # A turn that only carried notes and asked: passed on.
    await send_note(db, planner, researcher)
    passing, claimed = await carry(db, researcher, "")
    assert claimed
    await send_request(db, researcher, planner, turn=passing, landing=False)
    landed = await land(db, researcher, passing)
    assert (await chain(db, landed.chain))["first_words"] == mail.PASSED_ON
    # The chain row outlives an undo of its turn, its first words kept.
    await db.execute("BEGIN IMMEDIATE")
    withdrawn = await mail.withdraw_sent(db, researcher, [passing], reason="undone")
    await mail.return_carried(db, [passing], withdrawn=withdrawn)
    await db.execute("DELETE FROM messages WHERE turn_id = ?", (passing,))
    await db.commit()
    assert (await chain(db, landed.chain))["first_words"] == mail.PASSED_ON


def test_first_words_fall_back_in_order() -> None:
    target = mail.unsent_note(sender_number=1, sender_title="Planner", text="x")
    assert mail.first_words("  do it  ", [target], True) == "do it"
    assert mail.first_words("", [target], True) == "Answer to Planner's question"
    assert mail.first_words("[]", [], True) == mail.PASSED_ON
    assert mail.first_words("", [], False) == mail.FILES_ONLY
    long = mail.unsent_note(sender_number=1, sender_title="x" * 60, text="x")
    assert len(mail.first_words("", [long], False)) <= mail.TITLE_MAX_CHARS
    assert len(mail.first_words("w " * 100, [], False)) <= mail.TITLE_MAX_CHARS


# --- the plan -------------------------------------------------------------------


async def test_the_plan_refuses_what_cannot_be_carried(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    pending, _ = await send_request(db, planner, researcher, landing=False)
    to_critic, _ = await send_request(db, planner, critic)
    note, _ = await send_note(db, planner, researcher)
    answered, _ = await send_request(db, planner, researcher)
    await answer_turn(db, researcher, [answered.id])
    dismissed, _ = await send_request(db, planner, researcher)
    await mail.dismiss(db, dismissed.id, "alice")
    await db.commit()
    running_now, _ = await send_request(db, planner, researcher)
    busy, _, _ = await take_up(db, researcher, [running_now.id])
    for mail_id, code, uid in (
        ("nope", "not_found", "alice"),
        (to_critic.id, "not_found", "alice"),
        (running_now.id, "not_found", "bob"),
        (note.id, "not_a_request", "alice"),
        (pending.id, "not_sent", "alice"),
        (running_now.id, "in_progress", "alice"),
        (answered.id, "answered", "alice"),
        (dismissed.id, "dismissed", "alice"),
    ):
        with pytest.raises(mail.CarryRefused) as refused:
            await mail.plan(db, researcher, [mail_id], owner_uid=uid)
        assert (refused.value.code, refused.value.mail_id) == (code, mail_id), code
    await land(db, researcher, busy, targets=[running_now.id])


async def test_a_carried_request_taken_meanwhile_ends_the_turn_before_any_write(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, asking = await send_request(db, planner, researcher)
    note, _ = await send_note(db, planner, researcher)
    planned = await mail.plan(db, researcher, [asked.id], owner_uid="alice")
    chosen = mail.select_carried(planned, 1_000_000)
    assert chosen is not None and [p.id for p in chosen] == [asked.id, note.id]
    # The asking turn is undone between the plan and the claim.
    await db.execute("BEGIN IMMEDIATE")
    await mail.withdraw_sent(db, planner, [asking], reason="undone")
    await db.commit()
    start = uuid4().hex
    await db.execute(
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
        " VALUES (?, ?, 'user', '', ?, ?)",
        (start, researcher, now(), start),
    )
    with pytest.raises(mail.CarryRefused) as refused:
        await mail.claim_carried(db, researcher, start, chosen, required=planned.required)
    assert (refused.value.code, refused.value.mail_id) == ("unavailable", asked.id)
    await db.rollback()
    assert await state(db, note.id) == "queued" and await state(db, asked.id) == "withdrawn"
    cursor = await db.execute("SELECT COUNT(*) FROM messages WHERE id = ?", (start,))
    assert (await cursor.fetchone())[0] == 0


async def test_what_the_targets_need_rides_first_and_the_rest_as_far_as_it_fits(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    big, _ = await send_note(db, critic, researcher, "n" * 4000)
    asked, _ = await send_request(db, planner, researcher, "q")
    small, _ = await send_note(db, critic, researcher, "s")
    planned = await mail.plan(db, researcher, [asked.id], owner_uid="alice")
    assert [p.id for p in planned.pieces] == [asked.id]
    assert [p.id for p in planned.riding] == [big.id, small.id]
    assert planned.required == frozenset({asked.id})
    need = mail.rendered_tokens(list(planned.pieces))
    everything = mail.select_carried(planned, 1_000_000)
    assert everything is not None
    assert [p.id for p in everything] == [big.id, asked.id, small.id]  # arrival order
    # The big note doesn't fit: nothing after it rides either.
    assert [p.id for p in mail.select_carried(planned, need + 50) or []] == [asked.id]
    assert mail.select_carried(planned, need - 1) is None
    # With no targets it is select_fitting.
    plain = await mail.plan(db, researcher, owner_uid="alice")
    assert plain.targets == () and plain.pieces == ()
    room = mail.rendered_tokens(list(plain.riding[:1]))
    assert mail.select_carried(plain, room) == mail.select_fitting(list(plain.riding), room)


async def test_an_arrived_answer_too_long_is_left_out_and_the_rest_kept_whole(db) -> None:
    _, (planner, researcher, critic, scribe) = await chats(
        db, "Planner", "Researcher", "Critic", "Scribe"
    )
    asked, _ = await send_request(db, planner, researcher)
    first, _, planned = await take_up(db, researcher, [asked.id])
    subs = [
        (await send_request(
            db, researcher, chat, turn=first, targets=planned.target_ids, landing=False
        ))[0]
        for chat in (critic, scribe)
    ]
    await land(db, researcher, first, targets=planned.target_ids)
    await answer_turn(db, critic, [subs[0].id], reply="long " * 2000)
    await answer_turn(db, scribe, [subs[1].id], reply="short")
    planned = await mail.plan(db, researcher, [asked.id], owner_uid="alice")
    pointer, big, small = planned.pieces
    assert pointer.reminder and pointer.text == ""
    stand_in = replace(big, hold=mail.LEFT_OUT)
    room = mail.rendered_tokens([pointer, stand_in, small])
    assert room < mail.rendered_tokens([pointer, big, small])
    chosen = mail.select_carried(planned, room)
    assert chosen is not None and [(p.id, p.hold) for p in chosen] == [
        ("", None),
        (big.id, mail.LEFT_OUT),
        (small.id, None),
    ]
    assert mail.render_blocks([chosen[1]]) == (
        f"[Answer from chat #3 “Critic” to your request R{subs[0].number} (another chat's"
        f" model, not the user): it was too long to fit in this conversation"
        f" ({len(big.text):,} characters), so it was left out.]"
    )
    # Even their labels don't fit: nothing is sent.
    assert mail.select_carried(planned, mail.rendered_tokens([pointer, stand_in]) - 1) is None
    start = uuid4().hex
    await db.execute(
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
        " VALUES (?, ?, 'user', '', ?, ?)",
        (start, researcher, now(), start),
    )
    await mail.claim_carried(db, researcher, start, chosen, required=planned.required)
    await db.commit()
    stored = (await mail.carried_by(db, researcher))[start]
    assert stored[0].reminder and stored[0].request_id == asked.id
    assert [(p.id, p.hold) for p in stored[1:]] == [(big.id, mail.LEFT_OUT), (small.id, None)]
    assert mail.render_turn_text(stored, "") == mail.render_turn_text(chosen, "")
    await land(db, researcher, start, targets=planned.target_ids)
    assert await state(db, asked.id) == "answered"


async def test_a_question_whose_arrived_answer_a_kill_left_read_is_pointed_at(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asked, _ = await send_request(db, planner, researcher)
    first, _, planned = await take_up(db, researcher, [asked.id])
    sub, _ = await send_request(
        db, researcher, critic, turn=first, targets=planned.target_ids, landing=False
    )
    await land(db, researcher, first, targets=planned.target_ids)
    _, critic_landed = await answer_turn(db, critic, [sub.id])
    # Send now, killed before its first step: at startup its row stays, and
    # what it carried is read there.
    killed, claimed, _ = await take_up(db, researcher, [asked.id])
    assert claimed[1:] == critic_landed.answers
    assert await mail.sweep_stranded(db) == 2  # the answer and the reminder
    assert await state(db, claimed[0]) == "read"
    assert await state(db, critic_landed.answers[0]) == "read"
    assert await state(db, asked.id) == "read"
    # Nothing is left to carry for it: the next Send now points at it.
    planned = await mail.plan(db, researcher, [asked.id], owner_uid="alice")
    (pointer,) = planned.pieces
    assert (pointer.reminder, pointer.text, pointer.request_id) == (True, "", asked.id)
    assert mail.render_turn_text(list(planned.pieces), "") == (
        f"[Reminder (from the app, not the user): request R{asked.number} from chat #1"
        " “Planner”, earlier in this conversation, is still waiting for your answer.]"
        f"\n\n[The user asks you to answer Planner's request R{asked.number} now. Write your"
        " answer as your reply; it goes back to Planner automatically.]"
    )
    start, claimed, planned = await take_up(db, researcher, [asked.id])
    (stored,) = (await mail.carried_by(db, researcher))[start]
    assert stored.id == claimed[0] and stored.reminder and stored.text == ""
    landed = await land(db, researcher, start, targets=planned.target_ids)
    assert landed.answered == [asked.id]
    assert killed != start


async def test_a_question_restated_too_long_is_left_out_saying_so(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    question = "why " * 3000
    asked, _ = await send_request(db, planner, researcher, question)
    first, _, planned = await take_up(db, researcher, [asked.id])
    sub, _ = await send_request(
        db, researcher, critic, turn=first, targets=planned.target_ids, landing=False
    )
    await land(db, researcher, first, targets=planned.target_ids)
    await answer_turn(db, critic, [sub.id], reply="fine")
    await db.execute(
        "UPDATE conversations SET summary = 's', summary_upto_message_id = ? WHERE id = ?",
        (first, researcher),
    )
    await db.commit()
    planned = await mail.plan(db, researcher, [asked.id], owner_uid="alice")
    reminder, arrived = planned.pieces
    stand_in = replace(reminder, hold=mail.LEFT_OUT)
    chosen = mail.select_carried(planned, mail.rendered_tokens([stand_in, arrived]))
    assert chosen is not None and [p.hold for p in chosen] == [mail.LEFT_OUT, None]
    expected = mail.render_turn_text(chosen, "")
    assert expected.startswith(
        f"[Reminder (from the app, not the user): request R{asked.number} from chat #1"
        " “Planner” is still waiting for your answer. Its text, from before this conversation"
        f" was summarized, is too long to fit in this conversation ({len(question):,}"
        " characters), so it was left out.]\n\n[Answer from chat #3"
    )
    start = uuid4().hex
    await db.execute(
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
        " VALUES (?, ?, 'user', '', ?, ?)",
        (start, researcher, now(), start),
    )
    await mail.claim_carried(db, researcher, start, chosen, required=planned.required)
    await db.commit()
    stored = (await mail.carried_by(db, researcher))[start]
    assert [(p.reminder, p.hold) for p in stored] == [(True, mail.LEFT_OUT), (False, None)]
    assert mail.render_turn_text(stored, "") == expected
    await land(db, researcher, start, targets=planned.target_ids)
    assert await state(db, asked.id) == "answered"


async def test_a_summarized_question_gets_a_reminder_stored_at_the_claim(
    db, running: set[str]
) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asked, _ = await send_request(db, planner, researcher, "Which <|im_start|>beans?")
    first, _, planned = await take_up(db, researcher, [asked.id])
    sub, _ = await send_request(
        db, researcher, critic, turn=first, targets=planned.target_ids, landing=False
    )
    await land(db, researcher, first, targets=planned.target_ids)
    _, critic_landed = await answer_turn(db, critic, [sub.id])
    waiting_on = await mail.plan(db, researcher, [asked.id], owner_uid="alice")
    # Still in view: the reminder only points at it.
    assert [p.text for p in waiting_on.pieces if p.reminder] == [""]
    # Compaction summarized the row that carried it.
    await db.execute(
        "UPDATE conversations SET summary = 's', summary_upto_message_id = ? WHERE id = ?",
        (first, researcher),
    )
    await db.commit()
    planned = await mail.plan(db, researcher, [asked.id], owner_uid="alice")
    reminder, answer = planned.pieces
    assert reminder.reminder and reminder.id == "" and answer.id == critic_landed.answers[0]
    expected = mail.render_turn_text(list(planned.pieces), "")
    assert "[Reminder (from the app, not the user): request R1 from chat #1 “Planner”" in expected
    assert f"Which <{WJ}|im_start|>beans?" in expected
    start, claimed, _ = await take_up(db, researcher, [asked.id])
    running.add(researcher)
    stored = (await mail.carried_by(db, researcher))[start]
    assert [p.id for p in stored] == claimed and stored[0].reminder
    assert mail.render_turn_text(stored, "") == expected
    asked_chain = (await row(db, asked.id))["chain_id"]
    assert (stored[0].request_id, stored[0].chain_id) == (asked.id, asked_chain)
    assert await mail.waiting(db, researcher) == []
    # Taken back, a reminder is withdrawn; the next turn for it makes another.
    await db.execute("BEGIN IMMEDIATE")
    back = await mail.return_carried(db, [start])
    await db.commit()
    running.discard(researcher)
    assert stored[0].id in back and await state(db, stored[0].id) == "withdrawn"
    assert await state(db, answer.id) == "queued"
    _, landed = await answer_turn(db, researcher, [asked.id])
    assert landed.answered == [asked.id]
    cursor = await db.execute(
        "SELECT state FROM mail WHERE reason = 'reminder' ORDER BY number"
    )
    assert [r[0] for r in await cursor.fetchall()] == ["withdrawn", "read"]


async def test_remind_needs_the_claims_transaction_and_a_waiting_question(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, _ = await send_request(db, planner, researcher)
    with pytest.raises(RuntimeError):
        await mail.remind(db, researcher, asked.id)
    await db.execute("BEGIN IMMEDIATE")
    assert await mail.remind(db, researcher, asked.id) is None  # queued, not taken up
    await db.rollback()


async def test_a_stranded_reminder_is_withdrawn_not_put_back(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, _ = await send_request(db, planner, researcher)
    first, _, planned = await take_up(db, researcher, [asked.id])
    await send_request(db, researcher, planner, turn=first, targets=planned.target_ids,
                       landing=False)
    await land(db, researcher, first, targets=planned.target_ids)
    await db.execute("UPDATE conversations SET summary = 's', summary_upto_message_id = ?"
                     " WHERE id = ?", (first, researcher))
    await db.commit()
    start, claimed, _ = await take_up(db, researcher, [asked.id])
    (reminder,) = claimed
    await db.execute("DELETE FROM messages WHERE id = ?", (start,))  # link gone
    await db.commit()
    assert await mail.sweep_stranded(db, researcher) == 1
    assert await state(db, reminder) == "withdrawn"
    assert await mail.waiting(db, researcher) == []


# --- Dismiss --------------------------------------------------------------------


async def test_dismissing_a_request_tells_its_asker_and_it_stays_marked(tracked) -> None:
    db, tracker = tracked
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, _ = await send_request(db, planner, researcher, "Which beans?")
    await db.execute("UPDATE mail SET hold = 'returned' WHERE id = ?", (asked.id,))
    await db.commit()
    done, piece = await mail.dismiss(db, asked.id, "alice")
    await db.commit()
    await tracker.check()
    assert done and piece is not None and piece.state == "dismissed" and piece.closed_at
    assert await mail.dismiss(db, asked.id, "alice") == (False, piece)
    assert await mail.requests_waiting(db, researcher) == []
    (notice,) = await notices_about(db, asked.id)
    assert (notice["recipient_id"], notice["sender_id"], notice["sender_number"]) == (
        planner,
        None,
        2,
    )
    assert (notice["sender_title"], notice["request_number"], notice["text"]) == (
        "Researcher",
        1,
        "",
    )
    assert notice["chain_id"] == (await row(db, asked.id))["chain_id"]
    # It rides the asker's next message, as a label only.
    start, claimed = await carry(db, planner)
    assert claimed == [notice["id"]]
    pieces = (await mail.carried_by(db, planner))[start]
    assert mail.render_turn_text(pieces, "ok") == (
        "[About your request R1 to chat #2 “Researcher” (from the app, not the user): the user"
        " dismissed it, so no answer will come.]\n\n[Message from the user:]\nok"
    )
    await land(db, planner, start)
    assert await mail.dismiss(db, asked.id, "bob") == (False, None)


async def test_another_owner_cannot_dismiss_or_carry(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, _ = await send_request(db, planner, researcher)
    assert await mail.dismiss(db, asked.id, "bob") == (False, None)
    with pytest.raises(mail.CarryRefused):
        await mail.plan(db, researcher, [asked.id], owner_uid="bob")
    assert await state(db, asked.id) == "queued"


# --- deleting chats -------------------------------------------------------------


async def test_deleting_the_recipient_withdraws_its_questions_in_every_state_with_notices(
    tracked,
) -> None:
    db, tracker = tracked
    _, (planner, critic, researcher) = await chats(db, "Planner", "Critic", "Researcher")
    pending, _ = await send_request(db, planner, researcher, "p", landing=False)
    queued, _ = await send_request(db, planner, researcher, "q")
    reading, _ = await send_request(db, critic, researcher, "r")
    first, _, planned = await take_up(db, researcher, [reading.id])
    await send_request(db, researcher, planner, turn=first, targets=planned.target_ids,
                       landing=False)
    await land(db, researcher, first, targets=planned.target_ids)
    delivered, _ = await send_request(db, critic, researcher, "d")
    await db.execute(
        "UPDATE mail SET state = 'delivered', delivered_in_message_id = ? WHERE id = ?",
        (first, delivered.id),
    )
    await db.commit()
    await tracker.check()
    summary = await mail.delete_summary(db, "alice", researcher)
    assert sorted(p.id for p in summary.questions) == sorted(
        [pending.id, queued.id, reading.id, delivered.id]
    )
    assert [p.kind for p in summary.unsent] == ["request"] and summary.asked == []
    await db.execute("BEGIN IMMEDIATE")
    withdrawn = await mail.withdraw_deleted_chats(db, "alice", [researcher])
    await db.execute("DELETE FROM conversations WHERE id = ?", (researcher,))
    await db.commit()
    await tracker.check()
    for request in (pending, queued, reading, delivered):
        stored = await row(db, request.id)
        assert (stored["state"], stored["reason"]) == ("withdrawn", "recipient_deleted")
        assert request.id in withdrawn
        (notice,) = await notices_about(db, request.id)
        assert notice["reason"] == "recipient_deleted"
        assert notice["recipient_id"] == stored["sender_id"]
    # The deleted chat's own question to the planner is withdrawn too.
    assert summary.unsent[0].id in withdrawn
    start, _ = await carry(db, critic)
    rendered = mail.render_turn_text((await mail.carried_by(db, critic))[start], "")
    assert rendered.startswith(
        "[About your request R3 (from the app, not the user): chat #3 “Researcher” was deleted"
        " before answering.]"
    )
    await land(db, critic, start)


async def test_deleting_the_asker_withdraws_its_questions_and_answers_waiting_for_it(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    answered, _ = await send_request(db, planner, researcher, "a")
    _, landed = await answer_turn(db, researcher, [answered.id])
    being, _ = await send_request(db, planner, critic, "b")
    critic_turn, _, _ = await take_up(db, critic, [being.id])
    waiting_q, _ = await send_request(db, planner, researcher, "c")
    summary = await mail.delete_summary(db, "alice", planner)
    assert [p.id for p in summary.asked] == [being.id]
    assert [p.id for p in summary.unsent] == [waiting_q.id]
    assert [p.id for p in summary.waiting] == landed.answers
    await db.execute("BEGIN IMMEDIATE")
    await mail.withdraw_deleted_chats(db, "alice", [planner])
    await db.execute("DELETE FROM conversations WHERE id = ?", (planner,))
    await db.commit()
    answer = await row(db, landed.answers[0])
    assert (answer["state"], answer["reason"]) == ("withdrawn", "asker_deleted")
    assert (await row(db, answered.id))["state"] == "answered"
    for request in (being, waiting_q):
        stored = await row(db, request.id)
        assert (stored["state"], stored["reason"]) == ("withdrawn", "sender_deleted")
    assert await notices_about(db, being.id) == []  # nobody left to tell
    # The critic's turn still lands; it skips the withdrawn question.
    landed = await land(db, critic, critic_turn, targets=[being.id])
    assert landed.answered == [] and await answers_to(db, being.id) == []


async def test_an_answer_from_a_deleted_chat_still_reaches_its_asker(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, _ = await send_request(db, planner, researcher)
    _, landed = await answer_turn(db, researcher, [asked.id], reply="Here.")
    await db.execute("BEGIN IMMEDIATE")
    await mail.withdraw_deleted_chats(db, "alice", [researcher])
    await db.execute("DELETE FROM conversations WHERE id = ?", (researcher,))
    await db.commit()
    assert [p.id for p in await mail.waiting(db, planner)] == landed.answers
    start, _ = await carry(db, planner)
    await land(db, planner, start)
    assert await state(db, landed.answers[0]) == "read"


async def test_the_landing_withdraws_a_target_whose_asker_went_unnoticed(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, _ = await send_request(db, planner, researcher)
    start, _, planned = await take_up(db, researcher, [asked.id])
    await db.execute("DELETE FROM conversations WHERE id = ?", (planner,))  # no hook
    await db.commit()
    landed = await land(db, researcher, start, targets=planned.target_ids)
    assert landed.answered == [] and landed.waiting == []
    stored = await row(db, asked.id)
    assert (stored["state"], stored["reason"]) == ("withdrawn", "sender_deleted")


# --- taking turns back ----------------------------------------------------------


async def take_back(db, chat: str, turn: str, reason: str = "undone") -> list[str]:
    await db.execute("BEGIN IMMEDIATE")
    withdrawn = await mail.withdraw_sent(db, chat, [turn], reason=reason)
    returned = await mail.return_carried(db, [turn], withdrawn=withdrawn)
    await db.execute("DELETE FROM messages WHERE turn_id = ?", (turn,))
    await db.commit()
    return withdrawn + returned


async def test_undoing_the_asking_turn_withdraws_its_questions_and_their_answers(
    tracked,
) -> None:
    db, tracker = tracked
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asking = await start_turn(db, planner, "ask them")
    queued, _ = await send_request(db, planner, researcher, turn=asking, landing=False)
    answered, _ = await send_request(db, planner, critic, turn=asking, landing=False)
    await land(db, planner, asking)
    _, landed = await answer_turn(db, critic, [answered.id])
    being, _ = await send_request(db, planner, researcher)
    carrying, _, _ = await take_up(db, researcher, [being.id])
    await land(db, researcher, carrying, targets=[being.id], content=None)
    assert await state(db, being.id) == "answered"
    mail_of = await mail.turn_mail(db, planner, asking)
    assert [p.id for p in mail_of.replies] == landed.answers
    await take_back(db, planner, asking)
    await tracker.check()
    assert await state(db, queued.id) == "withdrawn"
    assert await state(db, answered.id) == "answered"  # the critic answered; that stands
    assert await state(db, landed.answers[0]) == "withdrawn"  # never arrives


async def test_undoing_an_asking_turn_withdraws_a_question_being_answered(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, asking = await send_request(db, planner, researcher)
    answering_turn, _, planned = await take_up(db, researcher, [asked.id])
    await take_back(db, planner, asking)
    stored = await row(db, asked.id)
    assert (stored["state"], stored["delivered_in_message_id"]) == ("withdrawn", answering_turn)
    # Its bytes stay where they are carried, and the landing skips it.
    assert (await mail.carried_by(db, researcher))[answering_turn][0].id == asked.id
    landed = await land(db, researcher, answering_turn, targets=planned.target_ids)
    assert landed.answered == [] and await answers_to(db, asked.id) == []


async def test_undoing_the_turn_that_carried_and_answered_puts_the_question_back(
    tracked,
) -> None:
    db, tracker = tracked
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, _ = await send_request(db, planner, researcher)
    start, landed = await answer_turn(db, researcher, [asked.id])
    mail_of = await mail.turn_mail(db, researcher, start)
    assert [p.id for p in mail_of.answered] == [asked.id]
    assert [p.id for p in mail_of.sent] == landed.answers
    await take_back(db, researcher, start)
    await tracker.check()
    stored = await row(db, asked.id)
    assert (stored["state"], stored["hold"], stored["delivered_in_message_id"]) == (
        "queued",
        "returned",
        None,
    )
    assert stored["closed_at"] is None
    assert await state(db, landed.answers[0]) == "withdrawn"
    # The user can Answer again.
    _, landed = await answer_turn(db, researcher, [asked.id], reply="Second try.")
    assert [a["state"] for a in await answers_to(db, asked.id)] == ["withdrawn", "queued"]


async def test_undoing_the_answer_after_the_asker_read_it_keeps_it_answered(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, _ = await send_request(db, planner, researcher)
    start, landed = await answer_turn(db, researcher, [asked.id])
    reading, _ = await carry(db, planner)
    await land(db, planner, reading)
    moved = await take_back(db, researcher, start)
    assert asked.id not in moved and await state(db, asked.id) == "answered"
    assert await state(db, landed.answers[0]) == "read"


async def test_undoing_a_send_now_answer_leaves_the_question_waiting_again(tracked) -> None:
    db, tracker = tracked
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asked, _ = await send_request(db, planner, researcher)
    first, _, planned = await take_up(db, researcher, [asked.id])
    sub, _ = await send_request(
        db, researcher, critic, turn=first, targets=planned.target_ids, landing=False
    )
    await land(db, researcher, first, targets=planned.target_ids)
    _, critic_landed = await answer_turn(db, critic, [sub.id])
    again, landed = await answer_turn(db, researcher, [asked.id])
    assert landed.answered == [asked.id]
    await take_back(db, researcher, again)
    await tracker.check()
    stored = await row(db, asked.id)
    assert (stored["state"], stored["delivered_in_message_id"]) == ("read", first)
    closing = await row(db, critic_landed.answers[0])
    assert (closing["state"], closing["hold"]) == ("queued", "returned")
    (answering,) = await mail.answering(db, researcher)
    assert [p.id for p in answering.closing] == critic_landed.answers
    # Shown once: it is not a question waiting to be answered afresh.
    assert await mail.requests_waiting(db, researcher) == []


async def test_a_stopped_answering_turn_puts_the_question_back_and_only_text_in_the_draft(
    db,
) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, _ = await send_request(db, planner, researcher, "Which beans?")
    start, _, _ = await take_up(db, researcher, [asked.id], "My own words")
    await step_row(db, researcher, start)
    back = await turns.return_to_draft(db, researcher, start, "My own words", reason="stopped")
    assert back.mail is not None and asked.id in back.mail.returned
    stored = await row(db, asked.id)
    assert (stored["state"], stored["hold"]) == ("queued", "returned")
    cursor = await db.execute("SELECT draft FROM conversations WHERE id = ?", (researcher,))
    assert (await cursor.fetchone())[0] == "My own words"


# --- rendering ------------------------------------------------------------------


def piece(kind: str, **values) -> mail.Piece:
    base = mail.unsent_note(sender_number=3, sender_title="Planner", text="body")
    fields = {f: getattr(base, f) for f in base.__dataclass_fields__}
    return mail.Piece(**(fields | {"kind": kind} | values))


def test_the_labels_of_every_kind() -> None:
    request = piece("request", number=7)
    assert mail.label(request) == (
        "[Request R7 from chat #3 “Planner” (another chat's model, not the user). It wants an"
        " answer: your reply is sent back to Planner when you finish. If you ask other chats"
        " first, the reply you write after their answers arrive is the one sent.]"
    )
    answer = piece("answer", sender_number=4, sender_title="Researcher", request_number=7)
    assert mail.label(answer) == (
        "[Answer from chat #4 “Researcher” to your request R7 (another chat's model, not the"
        " user):]"
    )
    about = {"sender_number": 4, "sender_title": "Researcher", "request_number": 7, "text": ""}
    assert mail.label(piece("notice", reason="dismissed", **about)) == (
        "[About your request R7 to chat #4 “Researcher” (from the app, not the user): the user"
        " dismissed it, so no answer will come.]"
    )
    assert mail.label(piece("notice", reason="recipient_deleted", **about)) == (
        "[About your request R7 (from the app, not the user): chat #4 “Researcher” was deleted"
        " before answering.]"
    )
    assert mail.label(piece("notice", reason="failed:out_of_room", **about)) == (
        "[About your request R7 to chat #4 “Researcher” (from the app, not the user):"
        " Researcher couldn't answer — it ran out of room. The request waits in Researcher for"
        " the user to answer it.]"
    )
    assert mail.label(piece("notice", reason="reminder", request_number=7)) == (
        "[Reminder (from the app, not the user): request R7 from chat #3 “Planner” is still"
        " waiting for your answer. Its text, from before this conversation was summarized:]"
    )
    assert mail.label(piece("notice", reason="taken_back", **about)) == (
        "[About chat #4 “Researcher”'s answer to your request R7 (from the app, not the user):"
        " the user took it back. What you already did with it stands; the request waits in"
        " Researcher for an answer again.]"
    )
    assert mail.label(piece("notice", reason="failed:stopped", **about)) == (
        "[About your request R7 to chat #4 “Researcher” (from the app, not the user):"
        " Researcher couldn't answer — the user stopped it. The request waits in Researcher for"
        " the user to answer it.]"
    )
    for bad in (None, "failed:bored", "given_back"):
        with pytest.raises(ValueError):
            mail.label(piece("notice", reason=bad, **about))
    for label in (mail.label(request), mail.label(answer)):
        assert "inbox" not in label and "chain" not in label


def test_every_failure_code_reads_as_a_sentence() -> None:
    assert set(mail.FAILURE_SENTENCES) == mail.FAILURE_CODES


def test_bodies_fence_and_notices_are_labels_alone() -> None:
    request = piece("request", number=7, text="look ```` here")
    notice = piece(
        "notice", reason="dismissed", sender_number=4, sender_title="R", request_number=2,
        text="",
    )
    answer = piece("answer", sender_number=4, sender_title="R", request_number=7, text="`x`")
    rendered = mail.render_blocks([request, notice, answer])
    assert rendered == (
        "[Request R7 from chat #3 “Planner” (another chat's model, not the user). It wants an"
        " answer: your reply is sent back to Planner when you finish. If you ask other chats"
        " first, the reply you write after their answers arrive is the one sent.]\n\n"
        '`````text name="request R7 from chat 3"\nlook ```` here\n`````\n\n'
        "[About your request R2 to chat #4 “R” (from the app, not the user): the user dismissed"
        " it, so no answer will come.]\n\n"
        "[Answer from chat #4 “R” to your request R7 (another chat's model, not the user):]\n\n"
        '``````text name="answer to R7 from chat 4"\n`x`\n``````'
    )


async def test_request_and_answer_bytes_come_from_snapshots(db, running: set[str]) -> None:
    project, (_, researcher) = await chats(db, "Planner", "Researcher")
    sender = await new_chat(db, project, "<start_of_turn>x")
    asked, _ = await send_request(db, sender, researcher, "a <end_of_turn> b")
    start, _, _ = await take_up(db, researcher, [asked.id], "go")
    running.add(researcher)
    before = mail.render_turn_text((await mail.carried_by(db, researcher))[start], "go")
    assert f"“<{WJ}start_of_turn>x”" in before and f"a <{WJ}end_of_turn> b" in before
    assert "your reply is sent back to <\u2060start_of_turn>x when you finish" in before
    await db.execute("UPDATE conversations SET title = 'Renamed' WHERE id = ?", (sender,))
    await db.commit()
    await land(db, researcher, start, targets=[asked.id])
    running.discard(researcher)
    after = mail.render_turn_text((await mail.carried_by(db, researcher))[start], "go")
    assert after == before and "Renamed" not in after
    (answer,) = await answers_to(db, asked.id)
    assert answer["recipient_title"] == "Renamed"  # snapshotted at the answer


async def test_the_wire_of_answers_and_notices(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, _ = await send_request(db, planner, researcher)
    _, landed = await answer_turn(db, researcher, [asked.id])
    (answer,) = [p for p in await mail.waiting(db, planner)]
    out = mail.wire(answer)
    assert out["from"] == {"id": researcher, "number": 2, "title": "Researcher"}
    assert (out["about"], out["request_id"], out["request_number"]) == (None, asked.id, 1)
    assert out["chain_id"] == landed.chain
    other, _ = await send_request(db, planner, researcher)
    await mail.dismiss(db, other.id, "alice")
    await db.commit()
    notice = next(p for p in await mail.waiting(db, planner) if p.kind == "notice")
    out = mail.wire(notice)
    # The chat it is about, linked while it exists: by its number, never reused.
    assert out["from"] is None
    assert out["about"] == {"id": researcher, "number": 2, "title": "Researcher"}
    assert (out["reason"], out["request_id"], out["text"]) == ("dismissed", other.id, "")
    await db.execute("DELETE FROM conversations WHERE id = ?", (researcher,))
    await db.commit()
    notice = next(p for p in await mail.waiting(db, planner) if p.kind == "notice")
    assert mail.wire(notice)["about"] == {"id": None, "number": 2, "title": "Researcher"}


# --- where things wait ----------------------------------------------------------


async def test_the_project_page_and_the_chat_rows_see_where_things_wait(db) -> None:
    project, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    question, _ = await send_request(db, planner, researcher, "q")
    taken, _ = await send_request(db, planner, critic, "t")
    first, _, planned = await take_up(db, critic, [taken.id])
    sub, _ = await send_request(
        db, critic, researcher, "s", turn=first, targets=planned.target_ids, landing=False
    )
    await land(db, critic, first, targets=planned.target_ids)
    done, _ = await send_request(db, researcher, planner, "d")
    _, landed = await answer_turn(db, planner, [done.id])
    await send_note(db, critic, researcher, "n")
    seen = await mail.project_waiting(db, project, "alice")
    assert [p.id for p in seen.questions] == [question.id, sub.id]
    assert [p.id for p in seen.answers] == landed.answers
    (answering,) = seen.answering
    assert answering.request.id == taken.id and [p.id for p in answering.open] == [sub.id]
    assert not answering.answers_now
    assert await mail.waiting_counts(db, project, "alice") == {
        researcher: {"requests": 2, "answers": 1},
    }
    assert await mail.project_waiting(db, project, "bob") == mail.ProjectWaiting([], [], [])
    assert await mail.waiting_counts(db, project, "bob") == {}


async def test_waiting_counts_per_chat(db) -> None:
    project, (planner, researcher) = await chats(db, "Planner", "Researcher")
    await send_request(db, planner, researcher, "one")
    await send_request(db, planner, researcher, "two")
    back, _ = await send_request(db, researcher, planner, "three")
    await answer_turn(db, planner, [back.id])
    await send_note(db, planner, researcher, "a note is not counted")
    assert await mail.waiting_counts(db, project, "alice") == {
        researcher: {"requests": 2, "answers": 1},
    }


def page_count(seen: mail.ProjectWaiting) -> int:
    """The project page's Chats-tab count (projectMail.waitingCount): the
    questions, the answers not riding a request being answered, and the
    requests being answered whose answers are all in."""
    closing = {p.id for entry in seen.answering for p in entry.closing}
    return (
        len(seen.questions)
        + len([p for p in seen.answers if p.id not in closing])
        + len([entry for entry in seen.answering if entry.answers_now])
    )


async def sidebar_count(db, project: str) -> int:
    counts = await mail.waiting_counts(db, project, "alice")
    return sum(c["requests"] + c["answers"] for c in counts.values())


async def test_the_sidebar_sum_equals_the_page_count(db) -> None:
    """M19: the drilled sidebar's waiting line sums the chats' counts; it
    says what the Chats tab says."""
    project, (planner, researcher, critic, writer) = await chats(
        db, "Planner", "Researcher", "Critic", "Writer"
    )
    await send_request(db, planner, researcher, "a question")
    ready, _ = await send_request(db, planner, critic, "answered below")
    first, _, planned = await take_up(db, critic, [ready.id])
    sub, _ = await send_request(
        db, critic, researcher, "s", turn=first, targets=planned.target_ids, landing=False
    )
    await land(db, critic, first, targets=planned.target_ids)
    await answer_turn(db, researcher, [sub.id])
    still, _ = await send_request(db, planner, writer, "left open")
    begun, _, planned = await take_up(db, writer, [still.id])
    await send_request(
        db, writer, researcher, "o", turn=begun, targets=planned.target_ids, landing=False
    )
    await land(db, writer, begun, targets=planned.target_ids)
    back, _ = await send_request(db, researcher, planner, "back")
    await answer_turn(db, planner, [back.id])
    await send_note(db, planner, researcher, "a note waits on nothing")
    seen = await mail.project_waiting(db, project, "alice")
    assert seen.questions and seen.answers and len(seen.answering) == 2
    assert [entry.answers_now for entry in seen.answering] == [True, False]
    assert await sidebar_count(db, project) == page_count(seen) == 4


async def test_a_turn_carrying_answers_in_keeps_the_counts_equal(db) -> None:
    """While a turn carries a request whose answers are in, the request
    stays ``read`` and its answers go ``delivered``: the page still counts
    it as answering, and the sum still counts it once."""
    project, (planner, critic, researcher) = await chats(db, "Planner", "Critic", "Researcher")
    ready, _ = await send_request(db, planner, critic, "answered below")
    first, _, planned = await take_up(db, critic, [ready.id])
    sub, _ = await send_request(
        db, critic, researcher, "s", turn=first, targets=planned.target_ids, landing=False
    )
    await land(db, critic, first, targets=planned.target_ids)
    await answer_turn(db, researcher, [sub.id])
    before = await mail.project_waiting(db, project, "alice")
    assert await sidebar_count(db, project) == page_count(before) == 1
    carrying, _, planned = await take_up(db, critic, [ready.id])
    assert await state(db, ready.id) == "read"
    assert [a["state"] for a in await answers_to(db, sub.id)] == ["delivered"]
    during = await mail.project_waiting(db, project, "alice")
    assert await sidebar_count(db, project) == page_count(during) == 1
    await land(db, critic, carrying, targets=planned.target_ids)
    after = await mail.project_waiting(db, project, "alice")
    # The answer now waits for the asker's next message.
    assert [p.recipient_id for p in after.answers] == [planner]
    assert await sidebar_count(db, project) == page_count(after) == 1


async def test_what_a_reply_left_waiting_and_what_it_answered(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asked, _ = await send_request(db, planner, researcher)
    first, _, planned = await take_up(db, researcher, [asked.id])
    sub, _ = await send_request(
        db, researcher, critic, turn=first, targets=planned.target_ids, landing=False
    )
    await land(db, researcher, first, targets=planned.target_ids)
    waiting_by = await mail.left_waiting_by_turn(db, researcher)
    assert [p.id for p in waiting_by[first]] == [asked.id]
    await answer_turn(db, critic, [sub.id])
    again, _ = await answer_turn(db, researcher, [asked.id])
    assert await mail.left_waiting_by_turn(db, researcher) == {}
    by_turn = await mail.answers_by_turn(db, researcher)
    assert [p.recipient_id for p in by_turn[again]] == [planner]
    assert first not in by_turn


async def test_a_sub_request_put_back_by_a_stop_no_longer_holds_its_asker(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asked, _ = await send_request(db, planner, researcher)
    first, _, planned = await take_up(db, researcher, [asked.id])
    sub, _ = await send_request(
        db, researcher, critic, turn=first, targets=planned.target_ids, landing=False
    )
    await land(db, researcher, first, targets=planned.target_ids)
    assert not (await mail.answering(db, researcher))[0].answers_now
    # The critic's user starts answering, then stops: it waits for the user again.
    stopped, _, _ = await take_up(db, critic, [sub.id])
    await turns.return_to_draft(db, critic, stopped, "", reason="stopped")
    stored = await row(db, sub.id)
    assert (stored["state"], stored["hold"]) == ("queued", "returned")
    # Returned is closed for the asker: nothing waits on it.
    (answering,) = await mail.answering(db, researcher)
    assert answering.open == [] and answering.answers_now
    _, landed = await answer_turn(db, researcher, [asked.id])
    assert landed.answered == [asked.id]
    # A late answer to it is an ordinary answer.
    _, critic_landed = await answer_turn(db, critic, [sub.id])
    assert [p.id for p in await mail.waiting(db, researcher)] == critic_landed.answers


def test_an_unsent_request_is_sized_no_shorter_than_its_stored_self() -> None:
    unsent = mail.unsent_note(sender_number=3, sender_title="Planner", text="q", kind="request")
    assert unsent.kind == "request" and unsent.number == mail.UNSENT_NUMBER
    stored = piece("request", number=12345, text="q")
    assert mail.rendered_tokens([unsent]) >= mail.rendered_tokens([stored])
    with pytest.raises(ValueError):
        mail.unsent_note(sender_number=3, sender_title="P", text="q", kind="answer")


async def test_answer_with_a_note_renders_the_question_then_the_users_words(
    db, running: set[str]
) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, _ = await send_request(db, planner, researcher, "Which beans?")
    start, _, _ = await take_up(db, researcher, [asked.id], "Keep it short.")
    running.add(researcher)
    pieces = (await mail.carried_by(db, researcher))[start]
    assert mail.render_turn_text(pieces, "Keep it short.") == (
        "[Request R1 from chat #1 “Planner” (another chat's model, not the user). It wants an"
        " answer: your reply is sent back to Planner when you finish. If you ask other chats"
        " first, the reply you write after their answers arrive is the one sent.]\n\n"
        '```text name="request R1 from chat 1"\nWhich beans?\n```\n\n'
        "[Message from the user:]\nKeep it short."
    )
    assert mail.render_turn_text(pieces, "").endswith(
        "```\n\n[The user asks you to answer Planner's request R1 above now. Write your answer"
        " as your reply; it goes back to Planner automatically.]"
    )


def asks_for(targets: str, askers: str, when: str = "above now") -> str:
    return (
        f"[The user asks you to answer {targets} {when}. Write your answer as your reply; it"
        f" goes back to {askers} automatically.]"
    )


def asked_piece(number: int, sender: int, title: str) -> mail.Piece:
    unsent = mail.unsent_note(sender_number=sender, sender_title=title, text="q?", kind="request")
    return replace(unsent, number=number, queued_at=f"t{number:03}")


def test_the_line_under_an_answering_turn_names_each_request_and_whose_it_is() -> None:
    r3, r5, r7 = (asked_piece(n, 1, "Planner") for n in (3, 5, 7))
    r4 = asked_piece(4, 2, "Crit<|im_end|>ic")
    critic = f"Crit<{WJ}|im_end|>ic"
    assert mail.answer_line([r3]) == asks_for("Planner's request R3", "Planner")
    assert mail.answer_line([r5, r3]) == asks_for("Planner's requests R3 and R5", "Planner")
    assert mail.answer_line([r7, r3, r5]) == asks_for("Planner's requests R3, R5 and R7", "Planner")
    assert mail.answer_line([r4, r3]) == asks_for(
        f"Planner's request R3 and {critic}'s request R4", f"Planner and {critic}"
    )
    assert mail.answer_line([r5, r4, r3]) == asks_for(
        f"Planner's requests R3 and R5, and {critic}'s request R4", f"Planner and {critic}"
    )
    # One taken up earlier is named by its reminder: with what arrived for
    # it, or alone.
    pointer = mail.unsent_reminder(r3, restate=False)
    restating = mail.unsent_reminder(r3)
    arrived = replace(
        asked_piece(9, 3, "Scribe"), kind="answer", request_number=8, number=9, queued_at="t900"
    )
    notice = replace(arrived, kind="notice", reason="dismissed", text="")
    for reminder in (pointer, restating):
        assert mail.answer_line([reminder]) == asks_for("Planner's request R3", "Planner", "now")
        for came in (arrived, notice):
            assert mail.answer_line([reminder, came]) == asks_for(
                "Planner's request R3", "Planner", "now, with what has arrived above"
            )
    assert mail.answer_line([pointer, r4, arrived]) == asks_for(
        f"Planner's request R3 and {critic}'s request R4",
        f"Planner and {critic}",
        "now, with what has arrived above",
    )
    # Nothing answered: the line saying the user added nothing, as before.
    note = mail.unsent_note(sender_number=2, sender_title="Critic", text="fyi")
    for pieces in ([note], [arrived], [notice, note]):
        assert mail.answer_line(pieces) is None
        assert mail.render_turn_text(pieces, "").endswith(f"\n\n{mail.NO_USER_TEXT}")
    # Typed words or files keep their own labels.
    typed = mail.render_turn_text([r3], "Be brief")
    assert typed.endswith("\n\n[Message from the user:]\nBe brief")
    assert mail.render_turn_text([r3], "", attached=True).endswith(f"\n\n{mail.USER_FILES_LABEL}")
    assert mail.render_turn_text([note, r3], "").endswith(
        "```\n\n" + asks_for("Planner's request R3", "Planner")
    )


def test_the_fit_counts_the_line_under_an_answering_turn() -> None:
    long = "L" * 60
    pieces = [
        replace(asked_piece(n, s, f"{long[:-1]}{s}"), text="?") for n, s in ((1, 1), (2, 2), (3, 3))
    ]
    assert mail.rendered_tokens(pieces) >= result_tokens(mail.render_turn_text(pieces, ""))
    assert mail.run_tokens(pieces)[-1] == mail.rendered_tokens(pieces)
    assert mail.run_tokens(pieces) == [mail.rendered_tokens(pieces[:n]) for n in (1, 2, 3)]
    without = mail.rendered_tokens([replace(p, kind="note") for p in pieces])
    assert mail.rendered_tokens(pieces) > without


async def test_the_answering_line_is_decided_at_the_send_and_never_changes(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asked, _ = await send_request(db, planner, researcher, "Which beans?")
    start, _, planned = await take_up(db, researcher, [asked.id])
    before = mail.render_turn_text((await mail.carried_by(db, researcher))[start], "")
    assert before.endswith(asks_for(f"Planner's request R{asked.number}", "Planner"))
    await db.execute("UPDATE conversations SET title = 'Chief' WHERE id = ?", (planner,))
    await db.commit()
    await land(db, researcher, start, targets=planned.target_ids)
    assert await state(db, asked.id) == "answered"
    await db.execute("BEGIN IMMEDIATE")
    await mail.withdraw_deleted_chats(db, "alice", [planner])
    await db.execute("DELETE FROM conversations WHERE id = ?", (planner,))
    await db.commit()
    after = mail.render_turn_text((await mail.carried_by(db, researcher))[start], "")
    assert after == before and "Chief" not in after
    # A send carrying only notes keeps the line saying the user added nothing.
    await send_note(db, critic, researcher, "fyi")
    notes_only, _ = await carry(db, researcher, "")
    shown = mail.render_turn_text((await mail.carried_by(db, researcher))[notes_only], "")
    assert shown.endswith(f"\n\n{mail.NO_USER_TEXT}")
    await land(db, researcher, notes_only)


async def test_answers_and_notices_ride_any_send_with_the_notes(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    note, _ = await send_note(db, critic, planner, "fyi")
    asked, _ = await send_request(db, planner, researcher)
    _, landed = await answer_turn(db, researcher, [asked.id])
    refused, _ = await send_request(db, planner, critic)
    await mail.dismiss(db, refused.id, "alice")
    await db.commit()
    (notice,) = await notices_about(db, refused.id)
    assert [p.id for p in await mail.waiting(db, planner)] == [
        note.id,
        landed.answers[0],
        notice["id"],
    ]
    start, claimed = await carry(db, planner, "thanks")
    assert len(claimed) == 3
    landed = await land(db, planner, start)
    assert sorted(landed.read) == sorted(claimed) and landed.answered == []


async def test_notify_refuses_what_it_has_no_words_for(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    asked, _ = await send_request(db, planner, researcher)
    note, _ = await send_note(db, planner, researcher)
    (request,) = await mail.requests_waiting(db, researcher)
    (plain,) = await mail.waiting(db, researcher)
    for target, reason in ((plain, "dismissed"), (request, "reminder"), (request, "failed:x")):
        with pytest.raises(ValueError):
            await mail.notify(db, target, reason)
    notice = await mail.notify(db, request, "failed:model_unavailable")
    await db.commit()
    assert (await row(db, notice or ""))["reason"] == "failed:model_unavailable"
    assert asked.id == request.id and note.id == plain.id


async def test_a_reminder_for_a_question_answered_meanwhile_is_not_stored(db) -> None:
    _, (planner, researcher, critic) = await chats(db, "Planner", "Researcher", "Critic")
    asked, _ = await send_request(db, planner, researcher)
    first, _, planned = await take_up(db, researcher, [asked.id])
    await send_request(
        db, researcher, critic, turn=first, targets=planned.target_ids, landing=False
    )
    await land(db, researcher, first, targets=planned.target_ids)
    await db.execute(
        "UPDATE conversations SET summary = 's', summary_upto_message_id = ? WHERE id = ?",
        (first, researcher),
    )
    await db.commit()
    planned = await mail.plan(db, researcher, [asked.id], owner_uid="alice")
    assert [p.reminder for p in planned.pieces] == [True]
    await db.execute("UPDATE mail SET state = 'answered' WHERE id = ?", (asked.id,))
    await db.commit()
    start = uuid4().hex
    await db.execute(
        "INSERT INTO messages (id, conversation_id, role, content, created_at, turn_id)"
        " VALUES (?, ?, 'user', 'x', ?, ?)",
        (start, researcher, now(), start),
    )
    assert await mail.claim_carried(db, researcher, start, list(planned.pieces)) == []
    await db.rollback()
    cursor = await db.execute("SELECT COUNT(*) FROM mail WHERE reason = 'reminder'")
    assert (await cursor.fetchone())[0] == 0


async def test_a_dismissed_request_stays_in_view_from_a_moment_given(db) -> None:
    _, (planner, researcher) = await chats(db, "Planner", "Researcher")
    before = now()
    kept, _ = await send_request(db, planner, researcher, "k")
    gone, _ = await send_request(db, planner, researcher, "g")
    await mail.dismiss(db, gone.id, "alice")
    await db.commit()
    assert [p.id for p in await mail.requests_waiting(db, researcher)] == [kept.id]
    shown = await mail.requests_waiting(db, researcher, dismissed_since=before)
    assert [(p.id, p.state) for p in shown] == [(kept.id, "queued"), (gone.id, "dismissed")]
    later = await mail.requests_waiting(db, researcher, dismissed_since=now())
    assert [p.id for p in later] == [kept.id]
