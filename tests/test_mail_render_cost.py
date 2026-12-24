"""Waiting-mail rendering in linear time: ``_blocks`` carries the longest
backtick run instead of re-scanning the growing message (byte-identical to
the old rendering, kept here), ``select_carried`` renders O(log n) times
instead of once per riding piece (and picks what the old loop picked), and
``run_tokens`` gives every leading run's ``rendered_tokens`` in one render,
which ``turnrun._mail_fit`` relies on."""

import math
import random
from dataclasses import replace

import pytest

from bungalow import attachments, mail


def piece(kind: str, **values) -> mail.Piece:
    base = mail.unsent_note(sender_number=3, sender_title="Planner", text="body")
    fields = {f: getattr(base, f) for f in base.__dataclass_fields__}
    return mail.Piece(**(fields | {"kind": kind} | values))


def old_blocks(pieces) -> list[str]:
    """``mail._blocks`` as it was: the whole growing message as
    ``preceding``."""
    out: list[str] = []
    rendered = ""
    for p in pieces:
        head = ("\n\n" if rendered else "") + mail.label(p)
        block = head
        if mail._has_body(p):
            block += attachments.inline_text_block(
                mail._info_name(p), mail.neutralize_markers(p.text), preceding=rendered + head
            )
        out.append(block)
        rendered += block
    return out


def old_select_carried(plan: mail.Plan, room: int) -> list[mail.Piece] | None:
    chosen = list(plan.pieces)
    if chosen and mail.rendered_tokens(chosen) > room:
        fitted = mail._leaving_out(chosen, room)
        if fitted is None:
            return None
        chosen = fitted
    for p in plan.riding:
        trial = sorted([*chosen, p], key=mail._arrival)
        if mail.rendered_tokens(trial) > room:
            break
        chosen = trial
    return sorted(chosen, key=mail._arrival)


def ticks(rng: random.Random) -> str:
    return "`" * rng.choice([0, 1, 2, 3, 4, 5, 7, 9])


def random_text(rng: random.Random) -> str:
    parts = []
    for _ in range(rng.randint(0, 6)):
        parts.append(rng.choice(["word", "x = 1", "```python", "\n", " ", "ok"]))
        parts.append(ticks(rng))
    return "".join(parts)


def random_piece(rng: random.Random, n: int) -> mail.Piece:
    kind = rng.choice(["note", "note", "request", "answer", "notice", "reminder"])
    common = {
        "id": f"m{n}",
        "number": n + 1,
        "sender_number": rng.randint(1, 9),
        "sender_title": "T" + ticks(rng) + "x" + ticks(rng),
        "queued_at": f"2026-10-04T00:00:{n:05d}",
        "text": random_text(rng),
        "request_number": rng.randint(1, 40),
    }
    if kind == "notice":
        return piece("notice", reason="dismissed", **common | {"text": ""})
    if kind == "reminder":
        return piece("notice", reason=mail.REMINDER, **common)
    return piece(kind, **common)


def test_blocks_are_byte_identical_to_the_old_rendering() -> None:
    rng = random.Random(1301)
    for trial in range(400):
        pieces = [random_piece(rng, n) for n in range(rng.randint(0, 9))]
        assert mail._blocks(pieces) == old_blocks(pieces), trial
    # Runs in titles and bodies both lengthen later fences.
    pieces = [
        piece("note", sender_title="a``````b", text="x"),
        piece("note", text="y ```` z"),
    ]
    assert mail.render_blocks(pieces) == "".join(old_blocks(pieces))
    assert "\n```````text" in mail.render_blocks(pieces)


def test_run_tokens_is_rendered_tokens_of_each_leading_run() -> None:
    rng = random.Random(7)
    for _ in range(150):
        pieces = [random_piece(rng, n) for n in range(rng.randint(1, 8))]
        runs = mail.run_tokens(pieces)
        assert runs == [mail.rendered_tokens(pieces[: i + 1]) for i in range(len(pieces))]


def random_plan(rng: random.Random) -> mail.Plan:
    count = rng.randint(0, 12)
    everything = [random_piece(rng, n) for n in range(count)]
    rng.shuffle(everything)
    split = rng.randint(0, count)
    needed = sorted(everything[:split], key=mail._arrival)
    riding = sorted(
        (p for p in everything[split:] if not (p.kind == "request" or p.reminder)),
        key=mail._arrival,
    )
    return mail.Plan((), tuple(needed), tuple(riding))


def test_select_carried_picks_what_the_old_loop_picked() -> None:
    rng = random.Random(42)
    checked = 0
    for _ in range(300):
        plan = random_plan(rng)
        total = mail.rendered_tokens(sorted([*plan.pieces, *plan.riding], key=mail._arrival))
        for room in {0, total // 3, total // 2, total - 1, total, total + 50}:
            assert mail.select_carried(plan, room) == old_select_carried(plan, room)
            checked += 1
    assert checked > 1000


@pytest.fixture
def renders(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    real = mail._blocks

    def counting(pieces):
        pieces = list(pieces)
        calls.append(len(pieces))
        return real(pieces)

    monkeypatch.setattr(mail, "_blocks", counting)
    return calls


def notes(n: int) -> list[mail.Piece]:
    return [
        piece("note", id=f"n{i}", number=i + 1, queued_at=f"2026-10-04T01:{i:05d}", text="x" * 40)
        for i in range(n)
    ]


def test_select_carried_renders_logarithmically_many_times(renders: list[int]) -> None:
    riding = notes(460)
    request = piece("request", id="r", number=999, queued_at="2026-10-04T00:00", text="q?")
    plan = mail.Plan((request,), (request,), tuple(riding))
    whole = mail.rendered_tokens([request, *riding])
    renders.clear()
    chosen = mail.select_carried(plan, whole // 2)
    assert chosen is not None and 100 < len(chosen) < 460
    assert len(renders) <= 2 * math.log2(len(riding)) + 3
    # With no targets: one pass.
    renders.clear()
    fitted = mail.select_carried(mail.Plan((), (), tuple(riding)), whole // 2)
    assert len(renders) == 1 and fitted == riding[: len(fitted)]


def test_a_notice_label_with_backticks_counts_for_later_fences() -> None:
    first = replace(
        piece("notice", reason="dismissed", text=""), sender_title="````````", request_number=1
    )
    second = piece("note", text="plain")
    assert mail._blocks([first, second]) == old_blocks([first, second])
    assert "\n`````````text" in mail.render_blocks([first, second])


def test_one_render_scans_each_character_a_bounded_number_of_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scanned: list[int] = []
    real = attachments.longest_backtick_run

    def counting(text: str) -> int:
        scanned.append(len(text))
        return real(text)

    monkeypatch.setattr(attachments, "longest_backtick_run", counting)
    rendered = mail.render_blocks(notes(460))
    assert sum(scanned) <= 3 * len(rendered)


async def test_mail_fit_renders_the_recipients_queue_once(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_mail_fit``: the new piece, then ONE render of queue + message for
    both sizes. The third render, ``_context_out``'s
    ``waiting_mail_estimate``, is not folded in: 3 renders, not 4."""
    from mail_fixtures import fresh_db, new_chat, new_project, send_note

    from bungalow import turnrun

    conn = await fresh_db(tmp_path)
    try:
        project = await new_project(conn)
        sender = await new_chat(conn, project, "Planner")
        recipient = await new_chat(conn, project, "Researcher")
        await conn.execute(
            "INSERT INTO model_settings (id, endpoint_id, model, context_length)"
            " VALUES ('ms', 'ep-1', 'test-model', 9000)"
        )
        await conn.commit()
        for i in range(30):
            await send_note(conn, sender, recipient, f"note {i} " + "`" * (i % 5))
        message = mail.unsent_note(sender_number=1, sender_title="Planner", text="y" * 400)
        calls: list[int] = []
        real = mail._blocks

        def counting(pieces):
            pieces = list(pieces)
            calls.append(len(pieces))
            return real(pieces)

        monkeypatch.setattr(mail, "_blocks", counting)
        fit = await turnrun._mail_fit(conn, "alice", tmp_path, "turn-x", recipient, [message])
        assert calls == [1, 30, 31]

        def reference(pieces):
            return [real_rendered(pieces[: i + 1]) for i in range(len(pieces))]

        real_rendered = mail.rendered_tokens
        monkeypatch.setattr(mail, "run_tokens", reference)
        again = await turnrun._mail_fit(conn, "alice", tmp_path, "turn-x", recipient, [message])
        assert again == fit
        assert fit.fits and fit.room > 0
        tight = await turnrun._mail_fit(
            conn, "alice", tmp_path, "turn-x", recipient, [replace(message, text="z" * 40000)]
        )
        assert not tight.fits and tight.room == fit.room
    finally:
        await conn.close()
