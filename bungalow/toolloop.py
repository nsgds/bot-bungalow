"""The tool loop's decisions, kept apart from the send's generation task
(``bungalow.turnrun``) so they are testable without HTTP: the loop
guard, the markers a step's results carry, the result allocation, the
message shapes a step is replayed in (a committed write's content replaced
by a short stand-in; a proposal's raw within its own reply, under a
budget), the early ends and their wording (with what taking the reply back
did to its files), the kept ends, and the coalescing of deltas before the
hub buffers them.

A step is a model request that called tools; every count here is of steps
committed. A turn makes at most ``limit`` steps, then one more request that
may only answer."""

import json
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from bungalow import tools, upstream
from bungalow.upstream import StepCall, clean_model_text

# Deltas are appended to the hub's buffer (replayed from the start to every
# subscriber) at most this often, or when this much text is pending.
DELTA_FLUSH_S = 0.1
DELTA_FLUSH_CHARS = 2048
# The same call (tool and arguments) this many times in one turn ends it.
GUARD_REPEATS = 3
# What a step's results leave unallocated, so the next request fits: at
# least this, or a tenth of the room.
RESERVE_MIN_TOKENS = 2048

# The early ends of a tool turn besides a Stop and a failure; each removes
# the whole turn and returns the message to the composer.
STEP_LIMIT = "step_limit"
LOOP_GUARD = "loop_guard"
OUT_OF_ROOM = "out_of_room"
CUT_OFF = "tool_call_cut_off"
PROJECT_MODE_OFF = "project_mode_off"
LIMIT_ENDS: tuple[str, ...] = (STEP_LIMIT, LOOP_GUARD, OUT_OF_ROOM, CUT_OFF)
# The early end put down to writes kept as proposals (``tools.relayed_result``),
# when the reply holds one and the kept ends are off (``TurnEnded.relayed``).
# Never the loop guard: those writes aren't counted.
RELAYED_ENDS: tuple[str, ...] = (STEP_LIMIT,)
# The one early end that keeps the turn: told the reply's file changes are
# used up, the model called a write tool again. That step is stored and is
# the turn's last — no further request — its last row marked
# (``messages.turn_end``) in the step's own commit; or, when the loop guard
# or the step limit trips on a write once they are used up (told or not),
# the steps before it, the last row marked after. The turn lands as a
# finished one without an answer, the mark sparing it from every sweep for
# turns left unfinished; the ``done`` terminal says so in a notice with
# this code.
CHANGES_LIMIT = "changes_limit"
# The other kept ends, marked and landed the same way: the reply proposed the
# same change ``PROPOSAL_REPEAT_END`` times (that step stored, then the end;
# the steps before when the guard trips on another call in it);
# it reached the step limit holding a proposal (the steps before, marked
# after); told its messages are used up, it sent again (that step stored,
# or, the loop guard tripping on a send then, the steps before).
PROPOSAL_REPEATED = "proposal_repeated"
MESSAGES_LIMIT = "messages_limit"
KEPT_END_CODES: tuple[str, ...] = (CHANGES_LIMIT, PROPOSAL_REPEATED, STEP_LIMIT, MESSAGES_LIMIT)

# The measurement's arms (``tools.arm``), defaulting to the shipped choice.
# Raw arguments: within the running reply, its proposals (and, in a relayed
# reply, its other refused writes) replay as the model sent them, newest
# first while their replaced texts total at most PROPOSAL_RAW_BUDGET
# characters; the rest, every later reply and a summary see stand-ins.
RAW_ARGUMENTS = bool(tools.arm("RAW_ARGUMENTS", 1))
PROPOSAL_RAW_BUDGET = tools.arm("RAW_BUDGET", 8000, high=1_000_000)
# The kept ends of a proposing reply: the same proposal this many times, and
# the step limit after any proposal. Off, both are removed as other early ends.
KEPT_ENDS = bool(tools.arm("KEPT_ENDS", 1))
PROPOSAL_REPEAT_END = tools.arm("REPEAT_END", 3, low=2, high=100)
# The message limit's kept end. Off, a resend past it goes on to the guard.
MESSAGES_KEPT_END = bool(tools.arm("MESSAGES_KEPT", 1))
# An ok write's text of at most this many characters replays as sent within
# its own reply; longer, and in every later reply, its stand-in.
WRITE_REPLAY_CAP = tools.arm("WRITE_REPLAY_CAP", 32000, high=1_000_000)
# What the loop guard found repeated, named on its end (``repeated``).
REPEATED_FILE_CALL, REPEATED_MESSAGE, REPEATED_LISTING = "file_call", "message", "list_chats"
_REPEATED = {
    REPEATED_FILE_CALL: "repeated the same file call",
    REPEATED_MESSAGE: "repeated the same message",
    REPEATED_LISTING: "listed the chats",
}

_BACK = "Nothing was kept — your message is back in the composer."
# In its place once the reply's file changes were taken back: what it wrote
# stays in the files' History, so "nothing was kept" would be untrue.
_BACK_FILES = "Your message is back in the composer."
# In its place when they couldn't be: the reply stays, and so does the message.
FILES_PENDING = (
    "The reply couldn't be taken back just now, so it and its file changes are still here. Press"
    " Undo to try again."
)
EARLIER_REPLY_UNDONE = "Your earlier reply was taken back first."


def relayed_end_reason(refusals: int) -> str:
    """Why a ``RELAYED_ENDS`` end came, after ``refusals`` writes kept as proposals."""
    if refusals == 1:
        return "it tried to change a file, which replies in this chat can only propose"
    return "it kept trying to change files, which replies in this chat can only propose"


class TurnEnded(Exception):
    """The loop ends the turn early: ``reason`` is one of the codes above;
    ``pictures`` — ``tools.BYTE_ROOM`` or ``tools.REPLY_LIMIT`` — when the
    reply had run out of pictures and the end came from asking for more (the
    loop guard or the step limit); ``changes`` when the loop guard tripped on
    a write once the reply's file changes were used up
    (``TurnState.changes_exhausted``) — the loop then keeps the turn
    (``CHANGES_LIMIT``) instead of removing it; ``messages`` likewise for a
    send once its messages were used up (``MESSAGES_LIMIT``); ``repeated``, what the loop
    guard found repeated — a file call, a message or the chat list — which
    the end names; ``relayed``, the refused writes a ``RELAYED_ENDS`` end is
    put down to (``TurnState.relayed_refusals``), else 0."""

    def __init__(
        self,
        reason: str,
        *,
        pictures: str | None = None,
        changes: bool = False,
        repeated: str = REPEATED_FILE_CALL,
        relayed: int = 0,
        messages: bool = False,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.pictures = pictures
        self.changes = changes
        self.messages = messages
        self.repeated = repeated
        self.relayed = relayed if reason in RELAYED_ENDS else 0


def after_steps(steps: int) -> str:
    if steps <= 0:
        return ""
    return " after 1 step" if steps == 1 else f" after {steps} steps"


def end_detail(
    reason: str,
    steps: int,
    limit: int,
    *,
    pictures: str | None = None,
    viewed: bool = False,
    files: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    pending: bool = False,
    repeated: str = REPEATED_FILE_CALL,
    relayed: int = 0,
    unread: bool = False,
) -> str:
    """The sentence an early end's ``detail`` carries — the client's notice,
    so an older client's generic wording still reads. ``pictures``: worded
    by the picture budget the reply had used up (``TurnEnded``), not as a
    repeated call; ``viewed``: an out-of-room end of a reply that had shown
    pictures; ``unread``: one of a reply that had only written;
    ``repeated``: what a loop guard found repeated (a file call, a message,
    the chat list); ``relayed``: the refused writes a step-limit
    end is put down to (``TurnEnded.relayed``) — it then says so
    (``relayed_end_reason``), with no advice.
    ``files``, what taking the reply back did to its files
    (``RevertReport.out()``), follows the message sentence — which then no
    longer says "Nothing was kept" — before the advice; ``pending`` (it
    couldn't be taken back) replaces both."""
    said = file_sentences(files) if files and not pending else ""

    def tail(what: str, advice: str = "") -> str:
        if pending:
            return f"{what} {FILES_PENDING}"
        back = f"{_BACK_FILES} {said}" if said else _BACK
        return " ".join(part for part in (what, back, advice) if part)

    if pictures and reason in (STEP_LIMIT, LOOP_GUARD):
        spent = (
            "had shown the most pictures one reply may"
            if pictures == tools.REPLY_LIMIT
            else "had shown as many as one send can carry"
        )
        return tail(
            f"Stopped{after_steps(steps)}: the model kept asking to see pictures after this reply"
            f" {spent}.",
            "Ask about fewer pages at once.",
        )
    if reason == OUT_OF_ROOM and viewed:
        return tail(
            f"Ran out of room{after_steps(steps)}: what it read and the pictures it viewed didn't"
            " fit in this chat.",
            "Ask about fewer pages, or a smaller part (one folder, or part of a file).",
        )
    if reason == STEP_LIMIT and relayed > 0:
        return tail(
            f"Stopped: the reply was still using tools after {limit} steps, the most allowed;"
            f" {relayed_end_reason(relayed)}."
        )
    if reason == STEP_LIMIT:
        return tail(
            f"Stopped: the reply was still using tools after {limit} steps, the most allowed.",
            "Try asking for less at once.",
        )
    if reason == LOOP_GUARD:
        what = f"Stopped: the model {_REPEATED[repeated]} {GUARD_REPEATS} times."
        if said or pending:
            return tail(what, "Try rephrasing.")
        return f"{what} Nothing was kept — your message is back in the composer; try rephrasing."
    if reason == OUT_OF_ROOM and unread:
        return tail(
            f"Ran out of room{after_steps(steps)}: what it wrote didn't fit in this chat.",
            "Ask for less at once.",
        )
    if reason == OUT_OF_ROOM:
        return tail(
            f"Ran out of room{after_steps(steps)}: what it read didn't fit in this chat.",
            "Ask about a smaller part (one folder, or part of a file).",
        )
    if reason == CUT_OFF:
        return tail(f"Stopped: a tool call was cut off at the output cap{after_steps(steps)}.")
    return tail(f"Stopped{after_steps(steps)}: Project Mode was turned off.")


def kept_notice(limit: int, *, proposed: bool = False) -> dict[str, str]:
    """The ``done`` terminal's notice when the change limit ended the turn
    and kept it: ``limit`` is the change limit the send ran with;
    ``proposed``, its changes were proposals (``tools.relayed_result``)."""
    kept = (
        "The changes it proposed are kept for you to apply"
        if proposed
        else "The files it changed are kept"
    )
    return {
        "code": CHANGES_LIMIT,
        "detail": (
            f"This reply stopped at its limit of {tools._count(limit, 'file change')}. {kept};"
            " ask for the rest in your next message."
        ),
    }


# The other kept ends' notices; ``{opening}`` "This reply stopped" or "This
# automatic reply stopped", ``{limit}`` the step limit.
PROPOSAL_REPEATED_NOTICE = (
    "{opening}: it proposed the same change again. The changes it proposed are kept for you to"
    " apply."
)
STEP_LIMIT_KEPT_NOTICE = (
    "{opening} after {limit} steps, the most allowed. The changes it proposed are kept for you"
    " to apply."
)
MESSAGES_LIMIT_NOTICE = (
    "{opening}: it tried to send more messages than one reply may. The messages it sent were"
    " delivered."
)
_KEPT_NOTICES = {
    PROPOSAL_REPEATED: PROPOSAL_REPEATED_NOTICE,
    STEP_LIMIT: STEP_LIMIT_KEPT_NOTICE,
    MESSAGES_LIMIT: MESSAGES_LIMIT_NOTICE,
}


def kept_end_notice(code: str, step_limit: int, *, automatic: bool = False) -> dict[str, str]:
    """The ``done`` terminal's notice for a kept end other than the change
    limit's (``kept_notice``)."""
    opening = "This automatic reply stopped" if automatic else "This reply stopped"
    return {
        "code": code,
        "detail": _KEPT_NOTICES[code].format(opening=opening, limit=f"{step_limit:,}"),
    }


# --- what taking a reply back did to its files, in words ------------------------------
# The server's copy of the client's notice (``fileNotice``), for the
# ``detail`` an older client shows: base names in curly quotes, lengthened to
# the shortest trailing path that tells two apart, at most three a sentence.

_TITLE_MAX = 24


def _display_names(paths: Sequence[str]) -> dict[str, str]:
    unique = list(dict.fromkeys(paths))
    segments = {path: [part for part in path.split("/") if part] for path in unique}
    depth = dict.fromkeys(unique, 1)

    def label(path: str) -> str:
        parts = segments[path]
        return "/".join(parts[-depth[path] :]) if parts else path

    while True:
        by_label: dict[str, list[str]] = {}
        for path in unique:
            by_label.setdefault(label(path), []).append(path)
        grew = False
        for group in by_label.values():
            if len(group) < 2:
                continue
            for path in group:
                if depth[path] < len(segments[path]):
                    depth[path] += 1
                    grew = True
        if not grew:
            return {path: label(path) for path in unique}


def _names(items: Sequence[Mapping[str, Any]], labels: Mapping[str, str]) -> str:
    shown = [f"“{labels.get(item['path'], item['path'])}”" for item in items[:3]]
    more = len(items) - len(shown)
    if more:
        return f"{', '.join(shown)} and {more} more"
    if len(shown) == 1:
        return shown[0]
    return f"{', '.join(shown[:-1])} and {shown[-1]}"


def _subject(by: Mapping[str, Any] | None) -> str:
    if not by:
        return "someone"
    if by.get("kind") == "you":
        return "you"
    title = by.get("title")
    if isinstance(title, str) and title:
        clipped = title if len(title) <= _TITLE_MAX else title[:_TITLE_MAX].rstrip() + "…"
        return f"“{clipped}”"
    return "a deleted chat" if by.get("conversation_id") is None else "another chat"


def _possessive(by: Mapping[str, Any] | None) -> str:
    if not by:
        return "a later"
    subject = _subject(by)
    return "your" if subject == "you" else f"{subject}'s"


def file_sentences(files: Mapping[str, Sequence[Mapping[str, Any]]] | None) -> str:
    """What taking a reply back did to the files it changed, one sentence
    per kind; empty when it changed none."""
    if not files:
        return ""
    listed = {name: list(files.get(name) or ()) for name in ("undone", "removed", "to_later")}
    kept = list(files.get("kept") or ())
    lost = list(files.get("lost") or ())
    everything = [item for items in (*listed.values(), kept, lost) for item in items]
    if not everything:
        return ""
    labels = _display_names([item["path"] for item in everything])
    out: list[str] = []
    undone = listed["undone"]
    if len(undone) == 1:
        out.append(
            f"The reply's change to {_names(undone, labels)} was undone; the file's History keeps"
            " what the reply wrote."
        )
    elif undone:
        out.append(
            f"The reply's changes to {_names(undone, labels)} were undone; each file's History"
            " keeps what the reply wrote."
        )
    removed = listed["removed"]
    if removed:
        out.append(
            f"{_names(removed, labels)}, which the reply created,"
            f" {'was' if len(removed) == 1 else 'were'} deleted."
        )
    later = listed["to_later"]
    for item in later[:3]:
        number = item.get("to_number")
        version = f" (version {number})" if isinstance(number, int) else ""
        out.append(
            f"{_names([item], labels)} went back to {_possessive(item.get('by'))} change{version}."
        )
    if len(later) > 3:
        out.append(f"{len(later) - 3} more went back to a later change.")
    changed = [item for item in kept if item.get("why") != "moved"]
    moved = [item for item in kept if item.get("why") == "moved"]
    if len(changed) == 1:
        out.append(
            f"{_names(changed, labels)} was left as it is: {_subject(changed[0].get('by'))} changed"
            " it since."
        )
    elif changed:
        out.append(f"{_names(changed, labels)} were left as they are: they were changed since.")
    if moved:
        one = len(moved) == 1
        out.append(
            f"{_names(moved, labels)} {'was left as it is' if one else 'were left as they are'}:"
            f" you renamed or moved {'it' if one else 'them'} since."
        )
    if lost:
        one = len(lost) == 1
        out.append(
            f"{_names(lost, labels)} couldn't be put back:"
            f" {'its earlier version was' if one else 'their earlier versions were'} deleted."
        )
    return " ".join(out)


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class TurnState:
    """What the loop carries from step to step."""

    steps: int = 0
    counts: Counter[tuple[str, str]] = field(default_factory=Counter)
    used_ids: set[str] = field(default_factory=set)
    # Whether a step called anything but a write or a message.
    read: bool = False
    # The previous request's prompt_tokens: the prefix of the next one.
    measured: int | None = None
    last_created: str | None = None
    started: float = field(default_factory=time.monotonic)
    end: str | None = None
    # Pictures the reply's tools have shown, and the stored image bytes the
    # conversation carries into its next request (the gate's weight, and
    # what the picture room is counted against).
    pictures: int = 0
    image_bytes: int = 0
    # Set once a picture call found no more can be shown (``tools.BYTE_ROOM``
    # or ``tools.REPLY_LIMIT``): later ones are answered alike without running.
    pictures_exhausted: str | None = None
    # The file changes the reply's steps committed (a version, a folder),
    # and each file's version from before the turn first wrote it (None: the
    # turn created it) — merged only after a step's commit.
    changes: int = 0
    bases: dict[str, str | None] = field(default_factory=dict)
    # Set once the changes the reply's steps stored reach the limit (never
    # from a step's pending writes, which its commit may still refuse):
    # later write calls are answered alike without running.
    changes_exhausted: bool = False
    # Set once a stored result told the model so — the write that took the
    # last change (``tools.last_change_note``), or a write answered as past
    # it (``tools.WRITES_STOPPED``): a later step that writes again ends the
    # turn kept.
    changes_told: bool = False
    # Calls whose last identical call ended "changed": retrying is what that
    # result asks for, so the next one isn't counted by the guard.
    retries: set[tuple[str, str]] = field(default_factory=set)
    # The turn's last stored row: what a kept end marks.
    last_row: str | None = None
    # The messages the reply's steps stored (each ``pending`` until the
    # turn lands), and what makes each one the same message again.
    messages_sent: int = 0
    sent_keys: set[tuple[str, str, bool]] = field(default_factory=set)
    # The write calls the reply's steps kept as proposals or found proposed
    # already (``tools.relayed_result``), what makes each the same proposal
    # (``tools.guard_key``), and the proposals kept: each one change, as a
    # write's file.
    relayed_refusals: int = 0
    proposed: set[tuple[str, str]] = field(default_factory=set)
    proposals: int = 0
    # Each proposed call's count, repeats included: what the kept end on a
    # repeated proposal counts (``proposal_repeat``).
    proposal_counts: Counter[tuple[str, str]] = field(default_factory=Counter)
    # Set once a stored result told the model its messages are used up (the
    # send that took the last one, or a send refused past it): a later step
    # that sends again ends the turn kept.
    messages_told: bool = False

    def proposal_repeat(self, keys: Sequence[tuple[str, str]]) -> bool:
        """Whether a step proposing ``keys`` makes one of them the
        ``PROPOSAL_REPEAT_END``th identical proposal of the reply."""
        step = Counter(keys)
        return any(self.proposal_counts[key] + n >= PROPOSAL_REPEAT_END for key, n in step.items())

    def stamp(self) -> str:
        """A ``created_at`` never before the previous row's: a clock step back
        between two steps must not reorder a call and its result."""
        now = _now()
        if self.last_created is not None:
            now = max(now, datetime.fromisoformat(self.last_created))
        self.last_created = now.isoformat()
        return self.last_created

    def count(
        self,
        calls: Sequence[StepCall],
        held: Sequence[bool] = (),
        exempt: Sequence[bool] = (),
    ) -> tuple[list[bool], bool]:
        """Count each call to run by tool and arguments (anywhere in the turn,
        error results included) — but not one whose identical call last ended
        ``changed``, nor one ``exempt`` (a write kept as a proposal after the
        reply's first, ``tools.relayed_result``), and one ``held`` (a read after a
        write call in the step, which may be deferred) only once it ran
        (``settle``): it is judged by the count it would reach, so identical
        reads that keep running behind write calls still trip. Returns, per
        call, whether its count reaches 2 (the repeat marker), and whether
        any reached ``GUARD_REPEATS`` — the turn then ends before anything
        runs."""
        repeated: list[bool] = []
        tripped = False
        for index, call in enumerate(calls):
            if index < len(exempt) and exempt[index]:
                repeated.append(False)
                continue
            key = (call.name, tools.guard_key(call))
            if index < len(held) and held[index]:
                reached = self.counts[key] + 1
                repeated.append(reached == 2)
                tripped = tripped or reached >= GUARD_REPEATS
                continue
            if key in self.retries:
                self.retries.discard(key)
                repeated.append(False)
                continue
            self.counts[key] += 1
            repeated.append(self.counts[key] == 2)
            tripped = tripped or self.counts[key] >= GUARD_REPEATS
        return repeated, tripped

    def settle(
        self, calls: Sequence[StepCall], outcomes: Sequence[str], held: Sequence[bool] = ()
    ) -> None:
        """Correct the counts once a step's results are known: a held call
        that ran after all counts now (a deferred one never ran, so its
        repeat is not the same call again); a call that ended ``changed``
        may be retried as it was."""
        for index, (call, outcome) in enumerate(zip(calls, outcomes, strict=False)):
            key = (call.name, tools.guard_key(call))
            if index < len(held) and held[index] and outcome != "deferred":
                self.counts[key] += 1
            if outcome == "error:changed":
                self.retries.add(key)


def markers(step: int, limit: int, repeated: bool, *, writes: bool = False) -> list[str]:
    """What a result of step ``step`` says after its content: the last step
    (the next request may only answer) and a repeated call — saying, where
    the reply may have changed files (``writes``), that an end undoes them."""
    out: list[str] = []
    if step >= limit:
        out.append(tools.LAST_STEP_MARKER_WRITES if writes else tools.LAST_STEP_MARKER)
    if repeated:
        out.append(tools.REPEAT_MARKER_WRITES if writes else tools.REPEAT_MARKER)
    return out


def tail_of(texts: Sequence[str]) -> str:
    return ("\n\n" + "\n".join(texts)) if texts else ""


def with_tail(result: tools.ToolResult, tail: str) -> tools.ToolResult:
    """A result the loop gives in place of running a call, its markers after it."""
    return tools.ToolResult(result.content + tail, result.ok, result.summary, result.outcome)


class Allocation:
    """How a step's results share the room its request left. A reserve stays
    unallocated; every call's minimum — the wrapper and the "no room" text
    with its markers — is set aside first, so every call id gets a result;
    the rest is shared in listed order, what a call leaves unused going to
    the later ones, each share capped at ``tools.RESULT_MAX_TOKENS``.
    Budgets are for a result's content, measured with
    ``tools.result_tokens``. ``floors`` are the texts each call may be
    answered with unrun (``tools.refusal_text``; ``NO_ROOM_TEXT`` when not
    given)."""

    def __init__(
        self,
        room_left: int,
        room: int,
        tails: Sequence[str],
        floors: Sequence[str] | None = None,
    ) -> None:
        self.reserve = max(RESERVE_MIN_TOKENS, room // 10)
        texts = floors if floors is not None else [tools.NO_ROOM_TEXT] * len(tails)
        self.minimums = [
            tools.result_tokens(text + tail) for text, tail in zip(texts, tails, strict=True)
        ]
        self.available = (
            room_left - self.reserve - sum(self.minimums) - len(tails) * tools.RESULT_WRAPPER_TOKENS
        )
        self.left = len(tails)

    def budget(self, index: int) -> int:
        share = max(0, min(tools.RESULT_MAX_TOKENS, self.available // max(1, self.left)))
        return self.minimums[index] + share

    def runs(self, index: int, tail: str) -> bool:
        """Whether call ``index``'s budget holds the floor's worth of content."""
        return self.budget(index) - tools.result_tokens(tail) >= tools.RESULT_FLOOR_TOKENS

    def picture_room(self, index: int) -> int:
        """What call ``index`` may take for its text and its pictures
        together: its minimum and its share of what is left — not capped at
        ``tools.RESULT_MAX_TOKENS``, which bounds text."""
        return self.minimums[index] + max(0, self.available // max(1, self.left))

    def take(self, tokens: int) -> None:
        """Take ``tokens`` more from what the later calls share."""
        self.available -= max(0, tokens)

    def spend(self, index: int, content: str, extra_tokens: int = 0) -> None:
        """Take a result's cost: its text, and ``extra_tokens`` — the
        pictures it shows, or what a write call that failed replays beyond
        its stand-in."""
        spent = tools.result_tokens(content) + extra_tokens
        self.available -= max(0, spent - self.minimums[index])
        self.left -= 1


# --- the replayed shapes (the loop's, and the wizard's second leg) -----------------


def step_message(
    content: str, trace: str | None, calls: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """A step as the next request replays it: the assistant message with
    its calls (``calls`` as stored: ``{id, name, arguments}``, the arguments
    the replayable string — never ``raw_arguments``), ``content`` possibly
    empty, the trace as ``reasoning_content`` when given."""
    message: dict[str, Any] = {
        "role": "assistant",
        "content": content or "",
        "tool_calls": [
            {
                "id": call["id"],
                "type": "function",
                "function": {"name": call["name"] or "unknown", "arguments": call["arguments"]},
            }
            for call in calls
        ],
    }
    if trace:
        message["reasoning_content"] = trace
    return message


def tool_message(
    call_id: str, name: str | None, content: str | list[dict[str, Any]]
) -> dict[str, Any]:
    """A call's result as the next request replays it; ``name`` because
    templates render a result under its function's name. ``content`` is its
    text, or content parts — the text, then the pictures it showed."""
    return {"role": "tool", "tool_call_id": call_id, "name": name or "unknown", "content": content}


def called_line(call: Mapping[str, Any]) -> str:
    """A call in a flattened turn: its stored arguments, or the cleaned raw
    text of a malformed one — a write call as what it asked for, never its
    content (the file holds that; edit_file's two texts, clipped), and a
    send_message as whom it addressed with its text clipped."""
    if call.get("name") in tools.WRITE_TOOL_NAMES:
        return _write_line(call)
    if call.get("name") == tools.SEND_MESSAGE:
        return _message_line(call)
    arguments = call.get("raw_arguments")
    if arguments is None:
        arguments = call.get("arguments") or "{}"
    return f"[Called {call.get('name') or 'unknown'} with {arguments}]"


# edit_file's texts in a flattened turn, each at most this long.
EDIT_TEXT_CHARS = 300
# A write call's content argument; and what a proposal's replay replaces.
_CONTENT_OF = {tools.WRITE_FILE: "content", tools.APPEND_FILE: "text"}
_REFUSED_OF = {**_CONTENT_OF, tools.EDIT_FILE: "new_text"}


def _parsed(call: Mapping[str, Any]) -> dict[str, Any] | None:
    if call.get("raw_arguments") is not None:
        return None
    try:
        parsed = json.loads(call.get("arguments") or "")
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _clipped_quote(text: str) -> str:
    kept = "".join("�" if "\ud800" <= ch <= "\udfff" else ch for ch in text)
    if len(kept) > EDIT_TEXT_CHARS:
        kept = kept[:EDIT_TEXT_CHARS] + "…"
    return json.dumps(kept, ensure_ascii=False)


def _lines_and_size(text: str) -> tuple[str, str]:
    size = len(text.encode("utf-8", "surrogatepass"))
    return tools._count(tools.line_count(text), "line"), tools._size(size)


def _write_line(call: Mapping[str, Any]) -> str:
    name = call["name"]
    parsed = _parsed(call)
    if parsed is None:
        return f"[Called {name} with arguments that weren't valid]"
    path = parsed.get("path")
    where = f" on {clean_model_text(path, EDIT_TEXT_CHARS)}" if isinstance(path, str) else ""
    if name == tools.EDIT_FILE:
        old, new = parsed.get("old_text"), parsed.get("new_text")
        if not isinstance(old, str) or not isinstance(new, str):
            return f"[Called edit_file{where}]"
        every = " every" if parsed.get("replace_all") in (True, "true") else ""
        texts = f"{_clipped_quote(old)} with {_clipped_quote(new)}"
        return f"[Called edit_file{where}: replace{every} {texts}]"
    text = parsed.get(_CONTENT_OF[name])
    if not isinstance(text, str):
        return f"[Called {name}{where}]"
    lines, size = _lines_and_size(text)
    if name == tools.WRITE_FILE:
        return f"[Called {name}{where}: {lines}, {size}]"
    return f"[Called {name}{where}: {lines}]"


def _message_line(call: Mapping[str, Any]) -> str:
    parsed = _parsed(call)
    if parsed is None:
        return "[Called send_message with arguments that weren't valid]"
    to = parsed.get("to")
    whom = f" to {clean_model_text(to, EDIT_TEXT_CHARS)}" if isinstance(to, str) else ""
    text = parsed.get("text")
    asking = ", asking for an answer" if parsed.get("wants_reply") in (True, "true") else ""
    if not isinstance(text, str):
        return f"[Called send_message{whom}{asking}]"
    size = tools._count(len(text), "character")
    return f"[Called send_message{whom}{asking}: {_clipped_quote(text)} ({size})]"


# A version number no file reaches: the stand-in at its longest, for sizing
# the replay of a call not yet committed.
LONGEST_NUMBER = 999_999


def stand_in(
    text: str,
    path: str,
    *,
    number: int | None = None,
    saved: bool = True,
    written: bool = True,
) -> str:
    """What a write call's content is replayed as: its size, and where to
    read it (``number``, the version it made, while that version exists) —
    or, for a write refused for want of room (not ``saved``), that it
    wasn't saved, and for one kept as a proposal (not ``written``) that it
    is one."""
    lines, size = _lines_and_size(text)
    if not written:
        return f"[{lines}, {size}, proposed as a change the person can apply; not saved]"
    if not saved:
        return f"[{lines}, {size}; not saved]"
    where = clean_model_text(path, EDIT_TEXT_CHARS)
    if number is None:
        return f"[{lines}, {size}, saved to {where}; read_file shows them]"
    return f"[{lines}, {size}, saved as version {number:,} of {where}; read_file shows them]"


def replayed_call(
    call: Mapping[str, Any],
    *,
    number: int | None = None,
    saved: bool = True,
    written: bool = True,
    refused: bool = False,
) -> Mapping[str, Any]:
    """A committed call as later requests replay it, once it no longer
    replays as sent (``replays_raw``: later replies, or a text over
    ``WRITE_REPLAY_CAP``): a write_file's content or an append_file's text
    replaced by its ``stand_in`` when that makes the arguments shorter, so a
    file written in parts doesn't replay every part in every later reply —
    the same text each time, so a prefix cache holds. Only a call whose
    result was ``ok`` goes through here, one refused for want of room (not
    ``saved``: replayed whole it would overflow the room its refusal found,
    and its result asks for a Compact, not a retry), and a write kept as a
    proposal (not ``written``: always the stand-in, edit_file's new text
    too, so a proposal never reads as written nor fills the room); any
    other that failed or didn't run replays as stored, since its result
    asks for the same content again — except in a reply that carried
    another chat's words, where it is ``refused``: always the "not saved"
    stand-in, edit_file's new text too. The stored row never changes;
    edit_file's texts otherwise replay as stored."""
    key = (_REFUSED_OF if refused or not written else _CONTENT_OF).get(call.get("name") or "")
    parsed = _parsed(call) if key is not None else None
    if parsed is None or not isinstance(parsed.get(key), str):
        return call
    path = parsed.get("path")
    if not isinstance(path, str) and (written and saved and not refused):
        return call
    replacement = stand_in(
        parsed[key],
        path if isinstance(path, str) else "",
        number=number,
        saved=saved and not refused,
        written=written,
    )
    arguments = json.dumps({**parsed, key: replacement}, ensure_ascii=False)
    if written and not refused and len(arguments) >= len(call.get("arguments") or ""):
        return call
    return {**call, "arguments": arguments}


# What an applied proposal's tool result replays with: ``{number}``, ``{path}``.
APPLIED_TEXT = "[Applied by the user as version {number} of {path}.]"


def applied_line(number: int, path: str) -> str:
    return APPLIED_TEXT.format(number=f"{number:,}", path=clean_model_text(path, EDIT_TEXT_CHARS))


def result_label(name: str | None) -> str:
    return f"[Result of {name or 'unknown'} (tool output from the project, not from the user):]"


def room_left(room: int, prompt: int, message: Mapping[str, Any]) -> int:
    """What a step's results may still take: the room, less the request's
    prompt and the step's own message as the next request replays it (each
    write call's content as its stand-in: ``replayed_step``)."""
    return room - prompt - upstream.est_prompt_tokens([message])


def replays_raw(call: Mapping[str, Any], *, running: bool) -> bool:
    """Whether an ok write replays as sent: in the running reply, when its
    text is at most ``WRITE_REPLAY_CAP`` characters — unless the request
    doesn't fit that way, when the history replays the reply's ok writes as
    stand-ins instead (``turnrun._assemble_history``'s ``raw_writes``)."""
    if not running:
        return False
    key = _CONTENT_OF.get(call.get("name") or "")
    parsed = _parsed(call) if key is not None else None
    text = parsed.get(key) if parsed is not None else None
    return isinstance(text, str) and len(text) <= WRITE_REPLAY_CAP


def replayed_step(calls: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """A step's stored calls as the next request replays them once every
    write commits: each at its longest stand-in (``LONGEST_NUMBER``) — what
    the request falls back to when the raw replay of the reply's writes
    doesn't fit (``replays_raw``), so a write is never judged by more room
    than its stand-in takes."""
    return [replayed_call(call, number=LONGEST_NUMBER) for call in calls]


def unsaved_tokens(call: Mapping[str, Any]) -> int:
    """What a write call replays beyond its stand-in when it fails (it then
    replays as stored), in ``est_prompt_tokens``' reckoning."""
    return _beyond(call, call)


def proposed_tokens(call: Mapping[str, Any]) -> int:
    """What a write kept as a proposal replays beyond ``replayed_step``'s
    reckoning (its proposal stand-in may be the longer)."""
    return _beyond(call, replayed_call(call, written=False))


def refused_tokens(call: Mapping[str, Any], *, proposed: bool, raw: bool) -> int:
    """What a refused write in a relayed reply replays beyond
    ``replayed_step``'s reckoning: as sent when ``raw``, the larger of that
    and its stand-in, which an older raw one may become."""
    standing = replayed_call(call, written=False) if proposed else replayed_call(call, refused=True)
    extra = _beyond(call, standing)
    return max(extra, _beyond(call, call)) if raw else extra


def refused_chars(call: Mapping[str, Any]) -> int:
    """What a refused write's stand-in replaces (content, text or new_text),
    in characters: what it takes of ``PROPOSAL_RAW_BUDGET`` replayed raw."""
    key = _REFUSED_OF.get(call.get("name") or "")
    parsed = _parsed(call) if key is not None else None
    text = parsed.get(key) if parsed is not None else None
    return len(text) if isinstance(text, str) else 0


def raw_calls(refused: Sequence[tuple[Any, Mapping[str, Any]]], budget: int) -> set[Any]:
    """The keys of the running reply's refused writes (``refused``: key and
    call, oldest first) replayed as the model sent them: the newest, while
    their replaced texts total at most ``budget`` characters; the first past
    it and every older one get their stand-ins."""
    chosen: set[Any] = set()
    total = 0
    for key, call in reversed(refused):
        total += refused_chars(call)
        if total > budget:
            break
        chosen.add(key)
    return chosen


def _beyond(call: Mapping[str, Any], replayed: Mapping[str, Any]) -> int:
    shorter = replayed_call(call, number=LONGEST_NUMBER)
    extra = len(replayed.get("arguments") or "") - len(shorter.get("arguments") or "")
    return -(-extra // 4) if extra > 0 else 0


# --- coalescing ------------------------------------------------------------------------


class Coalescer:
    """Merges ``reasoning``/``content`` deltas before they reach the hub's
    buffer: one event when ``DELTA_FLUSH_S`` has passed since the last one,
    when ``DELTA_FLUSH_CHARS`` are pending, when the kind changes, and before
    any other event. ``tick`` runs the time check on a chunk that carried
    no text, so a stream of tool-call deltas holds nothing back. One per
    request: its first delta goes out at once, so the wait for a step's
    first token is not lengthened."""

    def __init__(
        self,
        append: Callable[[dict[str, Any]], Awaitable[None]],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._append = append
        self._clock = clock
        self._kind: str | None = None
        self._parts: list[str] = []
        self._chars = 0
        self._last = float("-inf")

    async def add(self, kind: str, text: str) -> None:
        if self._kind is not None and kind != self._kind:
            await self.flush()
        self._kind = kind
        self._parts.append(text)
        self._chars += len(text)
        await self.tick()

    async def tick(self) -> None:
        if self._parts and (
            self._chars >= DELTA_FLUSH_CHARS or self._clock() - self._last >= DELTA_FLUSH_S
        ):
            await self.flush()

    async def flush(self) -> None:
        if self._parts and self._kind is not None:
            event = {"type": self._kind, "text": "".join(self._parts)}
            self._parts = []
            self._chars = 0
            await self._append(event)
        self._kind = None
        self._last = self._clock()
