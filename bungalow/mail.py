"""Mail between the chats of one project: what a ``send_message`` call
leaves for another chat, and how it reaches that chat's model.

A piece is inserted ``pending`` in the step commit of the call that sent it
(``insert_pending``); the sending turn's landing makes it ``queued``
(``land_turn``), and a Stop, early end or Undo of that turn withdraws it
instead (``withdraw_sent``) — so a reply that never lands has sent nothing.
A queued note, answer or notice rides the recipient's next turn: claimed
into that turn's start row in its insert transaction (``claim``,
``delivered``), and ``read`` once that turn lands. A request, an answer or
the notice that a request failed also starts one by itself: the scheduler's
automatic turn (``ready``, ``auto_plan``, its guarded ``claim_dispatching``),
charged to its chain when it lands (``charge``), given up on when stopped or
failed (``give_up``: the question held for the user, its asker told). A carrying
turn taken back puts its mail back to wait (``return_carried``; what a chat
since deleted sent is withdrawn instead). Both take-backs run inside the
caller's transaction and are keyed on start-row ids, before the turn's rows
go (the link is SET NULL by the delete).

A request rides only a turn started for it, which targets it (``plan``).
Every request a targeting turn sends is recorded against the turn's
targets (``mail_waits``); the answers and notices that close those
sub-requests are the waiting request's closing pieces and ride only a turn
that targets it. A request is answered only by a turn that targets it, once
its sub-requests are closed and every closing piece has been seen: that
turn's landing makes its final text the answer (``land_turn``). A user's
message answers only what the user sent it with. Each action of the user's
that asked or answered starts a chain (``mail_chains``); a piece belongs to
the chain of the turn that created it.

Kinds, states and holds are validated here, not by the schema, and every
state change is a row of ``TRANSITIONS`` — including the ones later parts
use; a test holds each ``UPDATE mail SET state`` below to the table.

A piece renders from its stored snapshots only (``render_turn_text``): a
label line, then the body fenced as a text attachment is, markers
neutralized (a notice about a request has a label only, a reminder its
request's text when it restates it; a piece ``LEFT_OUT`` for its length
its label alone, saying so), and with no text of the user's a line asking
for the answer when the turn answers requests (``answer_line``: its
targets are among what it carries). Nothing reads ``state`` or joins a
title, and a carried piece's hold is fixed while it stays linked, so a
linked piece renders the same bytes for as long as it stays linked. A notice is
from the app: its sender snapshot names the chat it is about. Logs carry
ids, numbers and counts, never text, titles or the ``to`` value."""

import re
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, NamedTuple
from uuid import uuid4

import aiosqlite

from bungalow import attachments, codec, filestore, keyring
from bungalow.log import logger
from bungalow.upstream import clean_model_text, result_tokens

TEXT_MAX_CHARS = 64_000
TITLE_MAX_CHARS = 60
# Text on the wire: the tool chips' preview length (tools.TOOL_PREVIEW_CHARS).
PREVIEW_CHARS = 2000
RECENT_LIMIT = 50
CANDIDATES_MAX = 20

NOTE, REQUEST, ANSWER, NOTICE = "note", "request", "answer", "notice"
KINDS: tuple[str, ...] = (NOTE, REQUEST, ANSWER, NOTICE)
PENDING, QUEUED, DELIVERED, READ = "pending", "queued", "delivered", "read"
ANSWERED, DISMISSED, WITHDRAWN = "answered", "dismissed", "withdrawn"
STATES: tuple[str, ...] = (PENDING, QUEUED, DELIVERED, READ, ANSWERED, DISMISSED, WITHDRAWN)
RETURNED = "returned"
# A carried answer or reminder too long for the turn's window: its label
# alone rides, saying so. Set at the claim and fixed while it stays carried.
LEFT_OUT = "left_out"
FAILED_PREFIX = "failed:"
# What a notice is about (its ``reason``); a reminder restates a request,
# and ``taken_back`` says an automatic answer the asker already has was undone.
DISMISSED_NOTICE, RECIPIENT_DELETED, REMINDER = "dismissed", "recipient_deleted", "reminder"
TAKEN_BACK = "taken_back"
# Why a piece was withdrawn when a chat went: its sender, or the asker an answer was for.
SENDER_DELETED, ASKER_DELETED = "sender_deleted", "asker_deleted"
ANSWER_CLIPPED = "[…answer clipped at 64,000 characters]"
# Why an automatic turn failed on a piece: the send's end and failure codes,
# ``stopped`` — the user's Stop gave up on it — and ``relayed_read_only``, a
# step-limit end still asking to write after its writes were refused (it
# carried another chat's words).
FAILURE_CODES = frozenset(
    {
        "stopped",
        "relayed_read_only",
        "model_unavailable",
        "upstream_timeout",
        "upstream_unreachable",
        "upstream_rejected",
        "upstream_failed",
        "step_limit",
        "loop_guard",
        "out_of_room",
        "tool_call_cut_off",
        "images_over_budget",
        "attachment_unavailable",
        "internal",
    }
)
_REASON = re.compile(r"[a-z][a-z0-9_:]{0,39}")
# How an automatic turn's failure reads to the asker, by code.
FAILURE_SENTENCES = {
    "stopped": "the user stopped it",
    "model_unavailable": "its model was unavailable",
    "upstream_timeout": "its model didn't respond in time",
    "upstream_unreachable": "its model couldn't be reached",
    "upstream_rejected": "its model refused the request",
    "upstream_failed": "its model stopped with an error partway through its reply",
    "step_limit": "it reached the most steps one reply may take",
    "loop_guard": "it repeated the same call too many times",
    "out_of_room": "it ran out of room",
    "tool_call_cut_off": "a tool call it made was cut off",
    "images_over_budget": "the pictures it was given were too large",
    "attachment_unavailable": "a file it was given was no longer available",
    "internal": "something went wrong in Bungalow",
    "relayed_read_only": (
        "it kept trying to change files, which an automatic reply can only propose"
    ),
}


def valid_hold(hold: str | None) -> bool:
    if hold is None or hold in (RETURNED, LEFT_OUT):
        return True
    return hold.startswith(FAILED_PREFIX) and hold[len(FAILED_PREFIX) :] in FAILURE_CODES


def check(kind: str, state: str, hold: str | None = None) -> None:
    """Raise ``ValueError`` for a kind, state or hold the table has no place for."""
    if kind not in KINDS:
        raise ValueError(f"mail kind {kind!r}")
    if state not in STATES:
        raise ValueError(f"mail state {state!r}")
    if not valid_hold(hold):
        raise ValueError(f"mail hold {hold!r}")


def _check_reason(reason: str) -> str:
    if not _REASON.fullmatch(reason):
        raise ValueError(f"mail reason {reason!r}")
    return reason


# --- the transition table ------------------------------------------------------


class Transition(NamedTuple):
    """One allowed state change: ``frm`` None is a piece's creation. ``actor``
    names the function below that makes it, or, for a later part's, what will;
    ``part`` is the step that first uses it."""

    frm: str | None
    to: str
    kinds: tuple[str, ...]
    guard: str
    actor: str
    part: str


_SENT = (NOTE, REQUEST)
_RIDE = (NOTE, ANSWER, NOTICE)

TRANSITIONS: tuple[Transition, ...] = (
    # Created.
    Transition(
        None, PENDING, _SENT,
        "a send_message call, in its step's commit, the recipient re-checked there",
        "insert_pending", "A",
    ),
    Transition(
        None, QUEUED, (ANSWER,),
        "the landing commit of a turn that targets the request, which it answers",
        "land_turn", "B",
    ),
    Transition(
        None, QUEUED, (NOTICE,),
        "a request dismissed, or its recipient deleted: to its asker",
        "notify", "B",
    ),
    Transition(
        None, QUEUED, (NOTICE,),
        "a waiting request a turn targets, restated when behind the compaction cutoff and"
        " pointed at otherwise, claimed in the same transaction",
        "remind", "B",
    ),
    Transition(
        None, QUEUED, (NOTICE,),
        "an automatic turn failed on a request, or an answer was taken back",
        "notify", "D",
    ),
    # The sending turn lands, or is taken back.
    Transition(
        PENDING, QUEUED, _SENT,
        "the sending turn landed and the recipient exists",
        "land_turn", "A",
    ),
    Transition(
        PENDING, WITHDRAWN, _SENT,
        "the sending turn landed after the recipient was deleted (a request: a notice to its"
        " asker)",
        "land_turn", "A",
    ),
    Transition(
        PENDING, WITHDRAWN, _SENT,
        "the sending turn was stopped, ended early, undone or swept",
        "withdraw_sent", "A",
    ),
    Transition(
        QUEUED, WITHDRAWN, _SENT,
        "the sending turn was undone before anything carried it",
        "withdraw_sent", "A",
    ),
    Transition(
        DELIVERED, WITHDRAWN, (REQUEST,),
        "the asking turn undone while it is answered; its bytes stay",
        "withdraw_sent", "B",
    ),
    Transition(
        READ, WITHDRAWN, (REQUEST,),
        "the asking turn undone while it waits on sub-requests",
        "withdraw_sent", "B",
    ),
    Transition(
        QUEUED, WITHDRAWN, (ANSWER, NOTICE),
        "its asking turn undone, or its answering turn undone while it is still queued",
        "withdraw_sent", "B",
    ),
    # Carried by the recipient.
    Transition(
        QUEUED, DELIVERED, KINDS,
        "claimed into a start row in its insert transaction, still queued and addressed there",
        "claim", "A",
    ),
    Transition(
        QUEUED, DELIVERED, KINDS,
        "an automatic turn's guarded claim of the piece that dispatched it (state, hold,"
        " recipient, pauses; the mode and the epoch read in the same transaction)",
        "claim_dispatching", "D",
    ),
    Transition(
        DELIVERED, READ, _RIDE,
        "the carrying turn landed",
        "land_turn", "A",
    ),
    Transition(
        DELIVERED, ANSWERED, (REQUEST,),
        "a turn targeting it landed, sub-requests closed and closing pieces seen",
        "land_turn", "B",
    ),
    Transition(
        DELIVERED, READ, (REQUEST,),
        "a turn targeting it landed with a sub-request open or a closing piece unseen",
        "land_turn", "B",
    ),
    Transition(
        READ, ANSWERED, (REQUEST,),
        "a later turn targeting it landed, everything closed and seen",
        "land_turn", "B",
    ),
    Transition(
        DELIVERED, WITHDRAWN, (REQUEST,),
        "a turn targeting it landed after its asker was deleted",
        "land_turn", "B",
    ),
    Transition(
        READ, WITHDRAWN, (REQUEST,),
        "a later turn targeting it landed after its asker was deleted",
        "land_turn", "B",
    ),
    Transition(
        DELIVERED, READ, KINDS,
        "startup: carried by a start row a kill left in the history, neither landed nor"
        " unfinished (the row stays, so its model will see it)",
        "sweep_stranded", "A",
    ),
    # The carrying turn taken back; the stranded belt.
    Transition(
        DELIVERED, QUEUED, KINDS,
        "the carrying turn was stopped, ended early, undone or swept",
        "return_carried", "A",
    ),
    Transition(
        READ, QUEUED, KINDS,
        "the carrying turn was undone after it landed",
        "return_carried", "A",
    ),
    Transition(
        DELIVERED, WITHDRAWN, _SENT,
        "the carrying turn was taken back after its sender chat was deleted",
        "return_carried", "A",
    ),
    Transition(
        READ, WITHDRAWN, _SENT,
        "the carrying turn was undone after its sender chat was deleted",
        "return_carried", "A",
    ),
    Transition(
        DELIVERED, WITHDRAWN, (NOTICE,),
        "a reminder whose carrying turn was taken back (the next turn for its request makes"
        " another)",
        "return_carried", "B",
    ),
    Transition(
        READ, WITHDRAWN, (NOTICE,),
        "a reminder whose carrying turn was undone",
        "return_carried", "B",
    ),
    Transition(
        ANSWERED, QUEUED, (REQUEST,),
        "the turn that carried and answered it was undone, its answer withdrawn (hold"
        " returned)",
        "return_carried", "B",
    ),
    Transition(
        ANSWERED, READ, (REQUEST,),
        "the turn that answered it was undone, its answer withdrawn, while the turn that"
        " carried it stays",
        "return_carried", "B",
    ),
    Transition(
        ANSWERED, QUEUED, (REQUEST,),
        "the automatic turn that carried and answered it was undone after its asker got the"
        " answer (hold returned; the asker told it was taken back)",
        "take_back", "D",
    ),
    Transition(
        ANSWERED, READ, (REQUEST,),
        "the automatic turn that answered it was undone after its asker got the answer, while"
        " the turn that carried it stays (the asker told it was taken back)",
        "take_back", "D",
    ),
    Transition(
        DELIVERED, QUEUED, KINDS,
        "stranded: its carrying row gone, or its carrying turn landed, the chat not generating",
        "sweep_stranded", "A",
    ),
    Transition(
        DELIVERED, WITHDRAWN, KINDS,
        "stranded, and its recipient deleted",
        "sweep_stranded", "A",
    ),
    Transition(
        DELIVERED, WITHDRAWN, _SENT,
        "stranded, and its sender chat deleted",
        "sweep_stranded", "A",
    ),
    Transition(
        DELIVERED, WITHDRAWN, (NOTICE,),
        "a stranded reminder (never put back to wait)",
        "sweep_stranded", "B",
    ),
    # The user.
    Transition(
        QUEUED, DISMISSED, _RIDE,
        "the user's Don't send",
        "dismiss", "A",
    ),
    Transition(
        QUEUED, DISMISSED, (REQUEST,),
        "the user's Dismiss; a notice goes to the asker",
        "dismiss", "B",
    ),
    # A chat is deleted (its own generation wound down first).
    Transition(
        PENDING, WITHDRAWN, KINDS,
        "addressed to a deleted chat (only notes and requests are ever pending; a request: a"
        " notice to its asker)",
        "withdraw_deleted_chats", "A",
    ),
    Transition(
        QUEUED, WITHDRAWN, KINDS,
        "addressed to a deleted chat (an answer: its asker)",
        "withdraw_deleted_chats", "A",
    ),
    Transition(
        DELIVERED, WITHDRAWN, KINDS,
        "addressed to a deleted chat",
        "withdraw_deleted_chats", "A",
    ),
    Transition(
        READ, WITHDRAWN, (REQUEST,),
        "a request addressed to a deleted chat; a notice to its asker",
        "withdraw_deleted_chats", "B",
    ),
    Transition(
        PENDING, WITHDRAWN, _SENT,
        "sent by a deleted chat",
        "withdraw_deleted_chats", "A",
    ),
    Transition(
        QUEUED, WITHDRAWN, _SENT,
        "sent by a deleted chat, not yet carried",
        "withdraw_deleted_chats", "A",
    ),
    Transition(
        DELIVERED, WITHDRAWN, (REQUEST,),
        "sent by a deleted chat while it is answered",
        "withdraw_deleted_chats", "B",
    ),
    Transition(
        READ, WITHDRAWN, (REQUEST,),
        "sent by a deleted chat while it waits on sub-requests",
        "withdraw_deleted_chats", "B",
    ),
    # Automatic delivery.
    Transition(
        QUEUED, WITHDRAWN, (ANSWER, NOTICE),
        "an automatic answer taken back while still queued",
        "withdraw_sent", "D",
    ),
    Transition(
        PENDING, WITHDRAWN, _SENT,
        "startup, or its chat's pre-flight sweep: the sending turn's start row is gone",
        "withdraw_orphaned", "D",
    ),
)


def allowed(kind: str, frm: str | None, to: str, actor: str | None = None) -> bool:
    """Whether the table has ``frm`` → ``to`` for ``kind`` (by ``actor``, when given)."""
    return any(
        t.frm == frm and t.to == to and kind in t.kinds and (actor is None or t.actor == actor)
        for t in TRANSITIONS
    )


# --- pieces --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Piece:
    """A mail row as read: the columns rendering, the wire and the rules use.
    ``about_id``: for a notice, the chat it is about as it is now (``None``
    once deleted), looked up by its number (``_about``)."""

    id: str
    number: int
    kind: str
    state: str
    hold: str | None
    reason: str | None
    asked: bool
    sender_id: str | None
    sender_number: int | None
    sender_title: str | None
    recipient_id: str | None
    recipient_number: int
    recipient_title: str
    request_number: int | None
    text: str
    sender_turn_id: str | None
    sender_message_id: str | None
    call_id: str | None
    delivered_in_message_id: str | None
    created_at: str
    queued_at: str | None
    delivered_at: str | None
    read_at: str | None
    closed_at: str | None
    request_id: str | None = None
    chain_id: str | None = None
    project_id: str = ""
    owner_uid: str = ""
    about_id: str | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any], *, sealed: bool = False) -> "Piece":
        """``sealed``: the sealed columns left as stored (no key needed)."""
        get = row.raw if sealed else row.__getitem__  # type: ignore[attr-defined]
        return cls(
            id=get("id"),
            number=int(get("number")),
            kind=get("kind"),
            state=get("state"),
            hold=get("hold"),
            reason=get("reason"),
            asked=bool(get("asked")),
            sender_id=get("sender_id"),
            sender_number=get("sender_number"),
            sender_title=get("sender_title"),
            recipient_id=get("recipient_id"),
            recipient_number=int(get("recipient_number")),
            recipient_title=get("recipient_title"),
            request_number=get("request_number"),
            text=get("text"),
            sender_turn_id=get("sender_turn_id"),
            sender_message_id=get("sender_message_id"),
            call_id=get("call_id"),
            delivered_in_message_id=get("delivered_in_message_id"),
            created_at=get("created_at"),
            queued_at=get("queued_at"),
            delivered_at=get("delivered_at"),
            read_at=get("read_at"),
            closed_at=get("closed_at"),
            request_id=get("request_id"),
            chain_id=get("chain_id"),
            project_id=get("project_id"),
            owner_uid=get("owner_uid"),
        )

    @property
    def reminder(self) -> bool:
        """A notice restating a waiting request (``remind``)."""
        return self.kind == NOTICE and self.reason == REMINDER


# A request's number before its step's commit hands one out: sized long.
UNSENT_NUMBER = 9_999_999


def unsent_note(
    *, sender_number: int, sender_title: str, text: str, kind: str = NOTE
) -> Piece:
    """A note (or a request, ``kind``) not yet stored, for sizing what it
    would add to the turn that carries it: a note's label names only its
    sender, a request's its number too (``UNSENT_NUMBER``, never shorter
    than the one it gets)."""
    if kind not in _SENT:
        raise ValueError(f"a call sends a note or a request, not {kind!r}")
    return Piece(
        id="",
        number=UNSENT_NUMBER if kind == REQUEST else 0,
        kind=kind,
        state=PENDING,
        hold=None,
        reason=None,
        asked=False,
        sender_id=None,
        sender_number=sender_number,
        sender_title=sanitize_title(sender_title),
        recipient_id=None,
        recipient_number=0,
        recipient_title="",
        request_number=None,
        text=text,
        sender_turn_id=None,
        sender_message_id=None,
        call_id=None,
        delivered_in_message_id=None,
        created_at="",
        queued_at=None,
        delivered_at=None,
        read_at=None,
        closed_at=None,
    )


# On a reminder, ``call_id`` holds the numbers of the request's own questions
# that were stopped and got no answer ("unanswered:4,7"): snapshots, like
# every number a label names.
_UNANSWERED = "unanswered:"


async def unanswered(conn: aiosqlite.Connection, request_id: str) -> list[int]:
    """The questions asked for ``request_id`` whose answer the person stopped
    (held ``returned``): they wait for the person, and nothing tells their
    asker, as a failed or dismissed one's notice does."""
    async with conn.execute(
        "SELECT s.number FROM mail_waits w JOIN mail s ON s.id = w.sub_id"
        " WHERE w.request_id = ? AND s.state = 'queued' AND s.hold = 'returned' ORDER BY s.number",
        (request_id,),
    ) as cursor:
        return [int(row["number"]) for row in await cursor.fetchall()]


def unsent_reminder(
    request: Piece, *, restate: bool = True, unanswered: Sequence[int] = ()
) -> Piece:
    """The reminder ``remind`` would store for a waiting ``request``, for
    sizing and rendering before it exists: its bytes are the stored one's.
    ``restate``: it holds the request's text (the model can no longer read
    it where it was carried); else it only points at the request, still in
    view. ``unanswered``: the questions it names as never answered. It sorts
    where the request arrived, so it renders before the answers it is carried
    with."""
    return Piece(
        id="",
        number=0,
        kind=NOTICE,
        state=PENDING,
        hold=None,
        reason=REMINDER,
        asked=False,
        sender_id=None,
        sender_number=request.sender_number,
        sender_title=request.sender_title,
        recipient_id=request.recipient_id,
        recipient_number=request.recipient_number,
        recipient_title=request.recipient_title,
        request_number=request.number,
        text=request.text if restate else "",
        sender_turn_id=None,
        sender_message_id=None,
        call_id=_UNANSWERED + ",".join(map(str, unanswered)) if unanswered else None,
        delivered_in_message_id=None,
        created_at="",
        queued_at=request.queued_at,
        delivered_at=None,
        read_at=None,
        closed_at=None,
        request_id=request.id,
        chain_id=request.chain_id,
        project_id=request.project_id,
        owner_uid=request.owner_uid,
    )


def wire(piece: Piece, *, clip: int = PREVIEW_CHARS) -> dict[str, Any]:
    """A piece on the wire: ``text`` clipped to ``clip`` characters with
    ``text_chars`` the whole length; titles are the snapshots. ``from`` is
    null for the app's own notices, whose ``about`` names the chat the
    notice is about (``{id, number, title}``: the request's recipient, or
    for a reminder its asker; ``id`` null once that chat is deleted); null
    on every other kind. ``request_id`` and ``request_number``: the request
    an answer or notice is about; ``chain_id``: what the user did that led
    to it."""
    notice = piece.kind == NOTICE
    party = (
        None
        if piece.sender_number is None
        else {
            "id": piece.about_id if notice else piece.sender_id,
            "number": piece.sender_number,
            "title": piece.sender_title,
        }
    )
    return {
        "id": piece.id,
        "number": piece.number,
        "kind": piece.kind,
        "state": piece.state,
        "hold": piece.hold,
        "reason": piece.reason,
        "asked": piece.asked,
        "from": None if notice else party,
        "about": party if notice else None,
        "to": {
            "id": piece.recipient_id,
            "number": piece.recipient_number,
            "title": _sanitized(piece.recipient_title),
        },
        "request_id": piece.request_id,
        "request_number": piece.request_number,
        "chain_id": piece.chain_id,
        "text": piece.text[:clip],
        "text_chars": len(piece.text),
        "created_at": piece.created_at,
        "queued_at": piece.queued_at,
        "delivered_at": piece.delivered_at,
        "read_at": piece.read_at,
        "closed_at": piece.closed_at,
    }


def _now() -> str:
    # Fixed width: arrival order compares these as strings.
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _marks(values: Sequence[object]) -> str:
    return ",".join("?" * len(values))


# --- titles and markers --------------------------------------------------------

_TITLE_DROP = str.maketrans("", "", "“”\"[]`")


def sanitize_title(title: str) -> str:
    """A chat title as a snapshot: whitespace runs (newlines included) made
    one space, controls, format characters and separators dropped, then the
    characters a label or a mention could be forged with (curly and straight
    double quotes, square brackets, backticks), clipped to 60 characters."""
    return _sanitized(title) or "Untitled"


def _sanitized(title: str) -> str:
    text = clean_model_text(" ".join(title.split()), len(title))
    text = " ".join(text.translate(_TITLE_DROP).split())
    return text[:TITLE_MAX_CHARS].strip()


_WORD_JOINER = "\u2060"
# A marker's name: never a space, a bracket, a bar or the joiner itself (so a
# second pass finds nothing).
_NAME = r"[^\s<>|｜\u2060]{1,64}"
# Bare tags that are special tokens or template structure somewhere.
_SHORT_TAGS = (
    "s|bos|eos|pad|unk|mask|think|tools|function|parameter|image|video|audio|img|quad|ref|box"
)
_MARKER = re.compile(
    # <|name|>, <|name>, <name|>: Gemma 4, Qwen, Llama 3, gpt-oss, Muse Glimmer.
    rf"<(?=\|{_NAME}\|?>|{_NAME}\|>)"
    # The same with full-width bars: DeepSeek.
    rf"|<(?=｜{_NAME}｜?>|{_NAME}｜>)"
    # <tag>, </tag> with an underscore or a colon in the name, in capitals, or
    # one of the short ones: Gemma 2 and 3's turns, Nemotron's <SPECIAL_11>
    # roles, the tool tags; never an HTML tag's name.
    # Possessive, and the first run stops at the first ``_`` or ``:``: linear
    # in a name that never closes.
    rf"|<(?=/?(?:[A-Za-z_](?:[^\W_]|[.-])*+[_:][\w:.-]*+|[A-Z]{{2,}}|{_SHORT_TAGS})>)"
    # Qwen's tool-call parts.
    r"|<(?=(?:function|parameter)=)"
    # Mistral's bracketed markers.
    r"|\[(?=/?(?:[A-Z]+_[A-Z_]+|INST|THINK|IMG|ARGS)\])"
)


def neutralize_markers(text: str) -> str:
    """``text`` with a word joiner after the ``<`` or ``[`` of everything
    shaped like a chat-template marker (``_MARKER``: bar tokens with the bar
    on either side or both, full-width or not; tags whose names no HTML tag
    has; the short special tags; bracketed capitals), so no engine can read
    another chat's words as a turn or role marker, whichever model the
    recipient runs. Deterministic and idempotent; the rule changes only with
    a deploy, which re-renders the bodies holding a newly caught marker
    once."""
    return _MARKER.sub(lambda m: m.group() + _WORD_JOINER, text)


# --- rendering -----------------------------------------------------------------

USER_TEXT_LABEL = "[Message from the user:]"
USER_FILES_LABEL = "[Attached by the user, with no message of their own:]"
NO_USER_TEXT = "[The user passed these on without a message of their own.]"
# The line under an automatic turn's pieces: the app started it, not the user.
AUTO_TEXT = "[No message from the user in this turn.]"


def _missing(reminder: Piece) -> str:
    held = (reminder.call_id or "").removeprefix(_UNANSWERED)
    if not held or held == reminder.call_id:
        return ""
    *before, last = [f"R{number}" for number in held.split(",")]
    named = f"requests {', '.join(before)} and {last}" if before else f"request {last}"
    it = "them" if before else "it"
    return (
        f" Your own {named} got no answer: the user stopped {it} or took {it} back. If your answer"
        " depends on that, say what is missing."
    )


def label(piece: Piece) -> str:
    """The line before a piece's fenced body, from its snapshots: a note's
    and a request's name their sender, an answer's its answerer and the
    request it answers, a notice's the request and the chat it is about. A
    piece left out (``LEFT_OUT``) says so and how long it was, in place of
    its body."""
    chat = f"chat #{piece.sender_number} “{neutralize_markers(piece.sender_title or '')}”"
    name = neutralize_markers(piece.sender_title or "")
    request = f"R{piece.request_number}"
    left_out = (
        f"too long to fit in this conversation ({len(piece.text):,} characters), so it was left"
        " out"
    )
    if piece.kind == NOTE:
        return f"[Note from {chat} (another chat's model, not the user):]"
    if piece.kind == REQUEST:
        return (
            f"[Request R{piece.number} from {chat} (another chat's model, not the user). It"
            f" wants an answer: your reply is sent back to {name} when you finish. If you ask"
            " other chats first, the reply you write after their answers arrive is the one"
            " sent.]"
        )
    if piece.kind == ANSWER:
        if piece.hold == LEFT_OUT:
            return (
                f"[Answer from {chat} to your request {request} (another chat's model, not the"
                f" user): it was {left_out}.]"
            )
        return (
            f"[Answer from {chat} to your request {request} (another chat's model, not the"
            " user):]"
        )
    reason = piece.reason or ""
    about = f"[About your request {request} to {chat} (from the app, not the user):"
    if reason == REMINDER:
        waits = f"[Reminder (from the app, not the user): request {request} from {chat}"
        missing = _missing(piece)
        if not piece.text:
            return (
                f"{waits}, earlier in this conversation, is still waiting for your answer."
                f"{missing}]"
            )
        if piece.hold == LEFT_OUT:
            return (
                f"{waits} is still waiting for your answer.{missing} Its text, from before this"
                f" conversation was summarized, is {left_out}.]"
            )
        return (
            f"{waits} is still waiting for your answer.{missing} Its text, from before this"
            " conversation was summarized:]"
        )
    if reason == DISMISSED_NOTICE:
        return f"{about} the user dismissed it, so no answer will come.]"
    if reason == RECIPIENT_DELETED:
        return (
            f"[About your request {request} (from the app, not the user): {chat} was deleted"
            " before answering.]"
        )
    if reason == TAKEN_BACK:
        return (
            f"[About {chat}'s answer to your request {request} (from the app, not the user): the"
            f" user took it back. What you already did with it stands; the request waits in"
            f" {name} for an answer again.]"
        )
    if reason.startswith(FAILED_PREFIX) and reason[len(FAILED_PREFIX) :] in FAILURE_SENTENCES:
        sentence = FAILURE_SENTENCES[reason[len(FAILED_PREFIX) :]]
        return (
            f"{about} {name} couldn't answer — {sentence}. The request waits in {name} for the"
            " user to answer it.]"
        )
    raise ValueError(f"no label for a notice about {reason!r}")


def _has_body(piece: Piece) -> bool:
    if piece.hold == LEFT_OUT:
        return False
    return piece.kind != NOTICE or (piece.reminder and bool(piece.text))


def _info_name(piece: Piece) -> str:
    if piece.kind == REQUEST:
        return f"request R{piece.number} from chat {piece.sender_number}"
    if piece.kind == ANSWER:
        return f"answer to R{piece.request_number} from chat {piece.sender_number}"
    if piece.reminder:
        return f"request R{piece.request_number} from chat {piece.sender_number}"
    return f"note from chat {piece.sender_number}"


def _blocks(pieces: Iterable[Piece]) -> list[str]:
    """Each piece's text in the message, its separator included: a block's
    fence is longer than every backtick run before it and in its body
    (``inline_text_block``), so no body closes its own fence and no fence
    left open swallows a later block. A notice about a request is its label
    alone. ``longest`` is the longest run so far: blocks are joined by blank
    lines, so no run spans two of them."""
    out: list[str] = []
    longest = 0
    for piece in pieces:
        head = ("\n\n" if out else "") + label(piece)
        block = head
        longest = max(longest, attachments.longest_backtick_run(head))
        if _has_body(piece):
            body = attachments.inline_text_block(
                _info_name(piece), neutralize_markers(piece.text), longest_before=longest
            )
            block += body
            longest = max(longest, attachments.longest_backtick_run(body))
        out.append(block)
    return out


def render_blocks(pieces: Iterable[Piece]) -> str:
    return "".join(_blocks(pieces))


def _listed(items: Sequence[str], last: str = " and ") -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])}{last}{items[-1]}"


def _asked(pieces: Sequence[Piece]) -> tuple[str, list[str], str] | None:
    """What a turn's pieces ask it to answer, named by asker and number, the
    askers, and when ("above now", or with what has arrived) — None when
    they ask nothing."""
    asks: dict[tuple[int | None, str], set[int]] = {}
    fresh, arrived = True, False
    for piece in pieces:
        if piece.kind == REQUEST:
            number = piece.number
        elif piece.reminder:
            number, fresh = piece.request_number or 0, False
        else:
            arrived = arrived or piece.kind in (ANSWER, NOTICE)
            continue
        asks.setdefault((piece.sender_number, piece.sender_title or ""), set()).add(number)
    if not asks:
        return None
    named: list[str] = []
    askers: list[str] = []
    for (_, title), numbers in sorted(asks.items(), key=lambda item: min(item[1])):
        name = neutralize_markers(title)
        noun = "request" if len(numbers) == 1 else "requests"
        named.append(f"{name}'s {noun} {_listed([f'R{n}' for n in sorted(numbers)])}")
        if name not in askers:
            askers.append(name)
    when = "above now" if fresh else "now, with what has arrived above" if arrived else "now"
    last = ", and " if any(len(numbers) > 1 for numbers in asks.values()) else " and "
    return _listed(named, last), askers, when


def answer_line(pieces: Sequence[Piece]) -> str | None:
    """The line under a turn's pieces when the user added nothing and the
    turn answers requests, from the pieces' snapshots: a turn's targets are
    always among what it carries (each request it carries, and a reminder
    for each one it took up earlier), named by asker and number — "above"
    when every one is carried here, and "with what has arrived above" for
    one taken up earlier whose answers or notices ride. None when the turn
    answers nothing."""
    found = _asked(pieces)
    if found is None:
        return None
    named, askers, when = found
    return (
        f"[The user asks you to answer {named} {when}. Write your answer as your"
        f" reply; it goes back to {_listed(askers)} automatically.]"
    )


def auto_line(pieces: Sequence[Piece]) -> str:
    """The line under an automatic turn's pieces, which no one typed: that
    the user sent nothing, and — when it answers a request — to write the
    answer as the reply, which goes back by itself."""
    found = _asked(pieces)
    if found is None:
        return AUTO_TEXT
    named, askers, when = found
    return (
        f"[No message from the user in this turn. Answer {named} {when}: write your answer"
        f" as your reply; it goes back to {_listed(askers)} automatically.]"
    )


def render_turn_text(
    pieces: Sequence[Piece], content: str, *, attached: bool = False, automatic: bool = False
) -> str:
    """A start row's text as its model sees it: with no mail exactly
    ``content``; otherwise the mail blocks, then the user's text under its
    label — or, with no text, the label the user's attachments follow
    (``attached``), or the line asking for the answer (``answer_line``), or
    the one saying the user added nothing. An automatic start row
    (``automatic``: no one typed it) ends on ``auto_line`` instead."""
    if automatic:
        return f"{render_blocks(pieces)}\n\n{auto_line(pieces)}" if pieces else AUTO_TEXT
    if not pieces:
        return content
    blocks = render_blocks(pieces)
    if content:
        return f"{blocks}\n\n{USER_TEXT_LABEL}\n{content}"
    if attached:
        return f"{blocks}\n\n{USER_FILES_LABEL}"
    return f"{blocks}\n\n{answer_line(pieces) or NO_USER_TEXT}"


_TAIL_TOKENS = max(
    result_tokens(f"\n\n{USER_TEXT_LABEL}\n"),
    result_tokens(f"\n\n{USER_FILES_LABEL}"),
    result_tokens(f"\n\n{NO_USER_TEXT}"),
)


def _tail_tokens(pieces: Sequence[Piece]) -> int:
    line = answer_line(pieces)
    tail = max(_TAIL_TOKENS, result_tokens(f"\n\n{auto_line(pieces)}"))
    return tail if line is None else max(tail, result_tokens(f"\n\n{line}"))


def _block_tokens(pieces: Sequence[Piece]) -> list[int]:
    return [result_tokens(block) for block in _blocks(pieces)]


def rendered_tokens(pieces: Sequence[Piece]) -> int:
    """What ``pieces`` add to a turn, counted conservatively
    (``upstream.result_tokens`` per block, plus the longest line that can
    follow them): 0 for none."""
    if not pieces:
        return 0
    return sum(_block_tokens(pieces)) + _tail_tokens(pieces)


def run_tokens(pieces: Sequence[Piece]) -> list[int]:
    """``rendered_tokens`` of each leading run of ``pieces``: the first
    piece, the first two, and so on (a block's bytes never depend on what
    follows it; the line after them changes only at a request, a reminder,
    an answer or a notice)."""
    runs: list[int] = []
    total, tail, answering = 0, _TAIL_TOKENS, False
    for i, tokens in enumerate(_block_tokens(pieces)):
        total += tokens
        piece = pieces[i]
        answering = answering or piece.kind == REQUEST or piece.reminder
        if answering and piece.kind != NOTE:
            tail = _tail_tokens(pieces[: i + 1])
        runs.append(total + tail)
    return runs


def select_fitting(pieces: Sequence[Piece], room: int) -> list[Piece]:
    """The longest leading run of ``pieces`` (arrival order) whose
    ``rendered_tokens`` fits in ``room``; the rest keep waiting."""
    return list(pieces[: sum(1 for tokens in run_tokens(pieces) if tokens <= room)])


# --- chats and addressing ------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Chat:
    """A project chat as mail addresses it: the title sanitized."""

    id: str
    number: int
    title: str


class Unresolved(Exception):
    """``to`` names no chat that may be sent to. ``code``: ``empty``,
    ``self``, ``deleted``, ``none`` or ``ambiguous``; ``message`` is the
    tool result's text; ``candidates`` the chats it lists."""

    def __init__(self, code: str, message: str, candidates: Sequence[Chat] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.message = message
        self.candidates = tuple(candidates)


async def project_chats(
    conn: aiosqlite.Connection, owner_uid: str, project_id: str
) -> list[Chat]:
    """The project's live chats, by number."""
    async with conn.execute(
        "SELECT id, project_number, title FROM conversations"
        " WHERE project_id = ? AND user_uid = ? ORDER BY project_number",
        (project_id, owner_uid),
    ) as cursor:
        rows = await cursor.fetchall()
    return [_chat(row) for row in rows]


def _chat(row: Mapping[str, Any]) -> Chat:
    return Chat(row["id"], int(row["project_number"]), sanitize_title(row["title"]))


_NUMBERED = re.compile(r"(?:@\[)?#([0-9]{1,9})(?:[\s\]].*)?", re.DOTALL)
_BARE_NUMBER = re.compile(r"[0-9]{1,9}")


# A title is far shorter: past this an address can't match one, and it is a
# model's to write as long as it likes.
_TO_MAX_CHARS = 512


def _number(to: str) -> int | None:
    if len(to) > _TO_MAX_CHARS:
        return None
    value = unicodedata.normalize("NFKC", to).strip()
    if match := _NUMBERED.fullmatch(value):
        return int(match.group(1))
    return int(value) if _BARE_NUMBER.fullmatch(value) else None


def _title_key(title: str) -> str | None:
    try:
        return filestore.name_key(_sanitized(title))
    except filestore.InvalidName:
        return None


def _shown(title: str) -> str:
    return f"“{neutralize_markers(title)}”"


def _listing(chats: Sequence[Chat]) -> str:
    shown = ", ".join(f"#{c.number} {_shown(c.title)}" for c in chats[:CANDIDATES_MAX])
    more = len(chats) - CANDIDATES_MAX
    return shown + (f", and {more} more" if more > 0 else "")


async def resolve(
    conn: aiosqlite.Connection, *, owner_uid: str, project_id: str, sender_id: str, to: str
) -> Chat:
    """The chat ``to`` names in the sender's project, or ``Unresolved``. A
    leading number wins (``#3``, ``3``, ``#3 anything``, the mention form
    ``@[#3 Title]``); otherwise an exact title, compared as names are (NFKC,
    case folded, invisibles dropped) after the snapshot's sanitizing, so a
    title as ``list_chats`` shows it matches. A number handed out and gone is
    a deleted chat (numbers start at 1 and are never reused); one never
    handed out is no chat. A title only the sender holds
    is the sender; several others holding it is ambiguous. Resolution never
    leaves the project, so another project's chat is simply not found."""
    chats = await project_chats(conn, owner_uid, project_id)
    others = [chat for chat in chats if chat.id != sender_id]
    number = _number(to)
    if number is not None:
        for chat in chats:
            if chat.number == number:
                if chat.id == sender_id:
                    raise Unresolved("self", _SELF)
                return chat
        async with conn.execute(
            "SELECT next_chat_number FROM projects WHERE id = ? AND owner_uid = ?",
            (project_id, owner_uid),
        ) as cursor:
            row = await cursor.fetchone()
        if row is not None and 1 <= number < int(row["next_chat_number"]):
            raise Unresolved("deleted", f"Chat #{number} was deleted.")
        raise Unresolved("none", _not_found(f"There is no chat #{number}.", others), others)
    key = _title_key(to)
    if key is None:
        raise Unresolved("empty", "Say which chat: its number, like #3, or its exact title.")
    matches = [chat for chat in others if _title_key(chat.title) == key]
    if len(matches) == 1:
        return matches[0]
    if matches:
        numbers = ", ".join(f"#{chat.number}" for chat in matches)
        raise Unresolved(
            "ambiguous",
            f"Several chats are called {_shown(matches[0].title)}: {numbers}. Use the number.",
            matches,
        )
    if any(chat.id == sender_id and _title_key(chat.title) == key for chat in chats):
        raise Unresolved("self", _SELF)
    first = f"No chat is called {_shown(sanitize_title(to))}."
    raise Unresolved("none", _not_found(first, others), others)


_SELF = "That is this chat. Send to another chat, or answer the user yourself."


def _not_found(first: str, others: Sequence[Chat]) -> str:
    if not others:
        return f"{first} This project has no other chat."
    return (
        f"{first} Chats here: {_listing(others)}. Use a number, or ask the user which chat"
        " they mean."
    )


# --- sending -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Inserted:
    """``insert_pending``'s answer: the stored piece's id and number, and the
    two chats as snapshotted."""

    id: str
    number: int
    sender: Chat
    recipient: Chat


async def next_mail_number(conn: aiosqlite.Connection, project_id: str, owner_uid: str) -> int:
    """Hand out the project's next mail number, in the caller's transaction."""
    async with conn.execute(
        "UPDATE projects SET next_mail_number = next_mail_number + 1"
        " WHERE id = ? AND owner_uid = ? RETURNING next_mail_number - 1 AS number",
        (project_id, owner_uid),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise LookupError("project not found")
    return int(row["number"])


async def insert_pending(
    conn: aiosqlite.Connection,
    *,
    owner_uid: str,
    sender_id: str,
    recipient_id: str,
    text: str,
    asked: bool = False,
    kind: str = NOTE,
    targets: Collection[str] = (),
    sender_turn_id: str,
    sender_message_id: str,
    call_id: str,
    now: str | None = None,
) -> Inserted | None:
    """Store a note or a request a step's call sent, ``pending`` until its
    turn lands, inside the step commit's write transaction (which the
    caller holds): both chats re-read there, the number handed out there,
    the titles snapshotted sanitized. None — nothing stored, no number used
    — when the recipient is no longer a chat of the sender's project
    (deleted since the call; the caller rewrites the result). ``asked``
    records a note sent with ``wants_reply`` before requests existed (never
    answerable). A request is recorded as a sub-request of each of
    ``targets`` — the sending turn's, requests addressed to the sender —
    in ``mail_waits``; a note waits on nothing, whatever the targets. A
    lone surrogate in ``text`` (which SQLite cannot store) becomes
    U+FFFD."""
    if not conn.in_transaction:
        raise RuntimeError("insert_pending runs inside the step commit's transaction")
    if kind not in _SENT or (asked and kind != NOTE):
        raise ValueError(f"a call sends a note or a request, not {kind!r}")
    if not text or len(text) > TEXT_MAX_CHARS:
        raise ValueError("mail text must be 1-64000 characters")
    async with conn.execute(
        "SELECT id, project_id, project_number, title FROM conversations"
        " WHERE user_uid = ? AND id IN (?, ?)",
        (owner_uid, sender_id, recipient_id),
    ) as cursor:
        rows = {row["id"]: row for row in await cursor.fetchall()}
    sender_row = rows.get(sender_id)
    if sender_row is None or sender_row["project_id"] is None:
        raise LookupError("the sender is not a project chat")
    if recipient_id == sender_id:
        raise ValueError("a chat does not send mail to itself")
    recipient_row = rows.get(recipient_id)
    if recipient_row is None or recipient_row["project_id"] != sender_row["project_id"]:
        return None
    sender, recipient = _chat(sender_row), _chat(recipient_row)
    project_id = sender_row["project_id"]
    mail_id, number = await _insert(
        conn,
        project_id=project_id,
        owner_uid=owner_uid,
        kind=kind,
        state=PENDING,
        sender_id=sender.id,
        sender_number=sender.number,
        sender_title=sender.title,
        recipient_id=recipient.id,
        recipient_number=recipient.number,
        recipient_title=recipient.title,
        sender_turn_id=sender_turn_id,
        sender_message_id=sender_message_id,
        call_id=call_id,
        text="".join("\ufffd" if "\ud800" <= ch <= "\udfff" else ch for ch in text),
        asked=1 if asked else None,
        created_at=now or _now(),
    )
    if kind == REQUEST and targets:
        wanted = list(dict.fromkeys(targets))
        await conn.execute(
            "INSERT OR IGNORE INTO mail_waits (request_id, sub_id) SELECT id, ? FROM mail"
            f" WHERE id IN ({_marks(wanted)}) AND owner_uid = ? AND kind = 'request'"
            " AND recipient_id = ?",
            (mail_id, *wanted, owner_uid, sender.id),
        )
    return Inserted(mail_id, number, sender, recipient)


_SEALED = ("text", "sender_title", "recipient_title")


async def _insert(conn: aiosqlite.Connection, **columns: Any) -> tuple[str, int]:
    """One mail row with the project's next number, in the caller's
    transaction. → ``(id, number)``."""
    columns["number"] = await next_mail_number(conn, columns["project_id"], columns["owner_uid"])
    columns["id"] = uuid4().hex
    for name in _SEALED:
        if name in columns:
            columns[name] = codec.seal(columns["project_id"], columns[name])
    names = ", ".join(columns)
    await conn.execute(
        f"INSERT INTO mail ({names}) VALUES ({_marks(list(columns))})", tuple(columns.values())
    )
    return columns["id"], columns["number"]


# --- landing and carrying ------------------------------------------------------


@dataclass(slots=True)
class Landed:
    """``land_turn``'s answer: the ids it moved and made, for logs and later
    events — the turn's own mail ``queued`` (``withdrawn`` instead, its
    recipient gone), what it carried ``read``, the targets it ``answered``
    with their ``answers`` in the same order, those left ``waiting`` on
    sub-requests, the ``notices`` it made and the ``chain`` it started."""

    queued: list[str]
    withdrawn: list[str]
    read: list[str]
    answered: list[str] = field(default_factory=list)
    answers: list[str] = field(default_factory=list)
    waiting: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    chain: str | None = None

    def __bool__(self) -> bool:
        return bool(
            self.queued
            or self.withdrawn
            or self.read
            or self.answered
            or self.waiting
            or self.notices
        )


async def _ids(conn: aiosqlite.Connection, sql: str, params: Sequence[object]) -> list[str]:
    async with conn.execute(sql, params) as cursor:
        return [row["id"] for row in await cursor.fetchall()]


# A chain's budgets when nothing says otherwise: the admin defaults.
HOP_BUDGET = 10
CHANGES_ALLOWED = 32


async def land_turn(
    conn: aiosqlite.Connection,
    conversation_id: str,
    turn_id: str,
    *,
    targets: Collection[str] = (),
    chain: str | None = None,
    budget: int = HOP_BUDGET,
    changes_allowed: int = CHANGES_ALLOWED,
    now: str | None = None,
) -> Landed:
    """The one landing hook, inside the commit that lands the turn (the
    answer's, or the kept step's), after its last row is written: the mail
    the turn sent becomes deliverable — withdrawn instead when its
    recipient was deleted since, a request with a notice back to this chat
    — and the notes, answers and notices it carried are read, its model
    having run on them.

    Then the answering rule, for each of the turn's targets — ``targets``
    (the plan's: the requests it carries, or the waiting one whose closing
    pieces it carries) and every request its start row carries — that is
    still ``delivered`` or ``read`` here: once all of its sub-requests are
    closed and every closing piece has been seen, it is answered with the
    turn's final text (``_answer_text``), the answer queued to its asker;
    otherwise it is ``read``, left for a later turn that targets it. One
    whose asker was deleted is withdrawn. A target already answered or
    withdrawn is skipped.

    A user's turn that sent a request or answered one starts a chain: its
    first words from the start row, the hop ``budget`` and the shared
    ``changes_allowed`` the limits in force give it, set on the start row,
    on the requests it sent (one withdrawn before it landed, its recipient
    deleted, included, with the notice about it) and on its answers (a note
    belongs to no chain). An automatic turn starts none: it is in the
    ``chain`` of the piece that dispatched it, and so is everything it sent
    and answered, notes included. Each change moves from one state only, so
    a repeat in the same commit does nothing."""
    now = now or _now()

    async def chain_of(targeted: Sequence[Piece], carried: bool) -> str:
        if chain is not None:
            return chain
        return await _start_chain(
            conn, conversation_id, turn_id, targeted, carried, now,
            budget=budget, changes_allowed=changes_allowed,
        )

    pending = {
        piece.id: piece
        for piece in await _pieces(
            conn,
            f"{_PIECE} WHERE sender_id = ? AND sender_turn_id = ? AND state = 'pending'"
            " AND kind IN ('note', 'request')",
            (conversation_id, turn_id),
        )
    }
    queued = await _ids(
        conn,
        "UPDATE mail SET state = 'queued', queued_at = ?"
        " WHERE sender_id = ? AND sender_turn_id = ? AND state = 'pending'"
        " AND kind IN ('note', 'request') AND recipient_id IS NOT NULL RETURNING id",
        (now, conversation_id, turn_id),
    )
    withdrawn = await _ids(
        conn,
        "UPDATE mail SET state = 'withdrawn', reason = 'recipient_deleted', closed_at = ?"
        " WHERE sender_id = ? AND sender_turn_id = ? AND state = 'pending'"
        " AND kind IN ('note', 'request') AND recipient_id IS NULL RETURNING id",
        (now, conversation_id, turn_id),
    )
    read = await _ids(
        conn,
        "UPDATE mail SET state = 'read', read_at = ?"
        " WHERE delivered_in_message_id = ? AND recipient_id = ? AND state = 'delivered'"
        " AND kind IN ('note', 'answer', 'notice') RETURNING id",
        (now, turn_id, conversation_id),
    )
    carried = await _ids(
        conn,
        "SELECT id FROM mail WHERE delivered_in_message_id = ? AND recipient_id = ?"
        " AND kind = 'request'",
        (turn_id, conversation_id),
    )
    wanted = list(dict.fromkeys([*targets, *carried]))
    live: dict[str, Piece] = {}
    if wanted:
        live = {
            piece.id: piece
            for piece in await _pieces(
                conn,
                f"{_PIECE} WHERE id IN ({_marks(wanted)}) AND recipient_id = ?"
                " AND kind = 'request' AND state IN ('delivered', 'read')",
                (*wanted, conversation_id),
            )
        }
    targeted = [live[mail_id] for mail_id in wanted if mail_id in live]
    # Every request the turn sent counts, one whose recipient was deleted
    # before the landing (here, or by the delete) included; the chain comes
    # first, so the notices back about them belong to it too.
    gone = await _ids(
        conn,
        "SELECT id FROM mail WHERE sender_id = ? AND sender_turn_id = ? AND kind = 'request'"
        " AND state = 'withdrawn' AND reason = 'recipient_deleted' AND chain_id IS NULL",
        (conversation_id, turn_id),
    )
    sent = [mail_id for mail_id in queued if pending[mail_id].kind == REQUEST] + gone
    if chain is not None:
        # Notes too: what an automatic turn sends is its chain's.
        sent = list(queued) + gone
    landed = Landed(queued, withdrawn, read)
    if sent:
        landed.chain = await chain_of(
            [request for request in targeted if request.sender_id is not None], bool(read)
        )
        await conn.execute(
            f"UPDATE mail SET chain_id = ? WHERE id IN ({_marks(sent)})",
            (landed.chain, *sent),
        )
    if gone:
        await conn.execute(
            "UPDATE mail SET chain_id = ? WHERE kind = 'notice' AND reason = 'recipient_deleted'"
            f" AND request_id IN ({_marks(gone)}) AND chain_id IS NULL",
            (landed.chain, *gone),
        )
    for mail_id in withdrawn:
        if pending[mail_id].kind == REQUEST:
            request = replace(pending[mail_id], chain_id=landed.chain)
            notice = await notify(conn, request, RECIPIENT_DELETED, now=now)
            if notice is not None:
                landed.notices.append(notice)
    answerable: list[Piece] = []
    left: list[Piece] = []
    orphaned: list[str] = []
    for request in targeted:
        if request.sender_id is None:
            orphaned.append(request.id)
        elif await _settled(conn, conversation_id, request.id):
            answerable.append(request)
        else:
            left.append(request)
    if answerable and landed.chain is None:
        landed.chain = await chain_of([*answerable, *left], bool(read))
    if answerable:
        me = await _chat_of(conn, conversation_id)
        text, final_row = await _answer_text(conn, conversation_id, turn_id, me.title)
        for request in answerable:
            if not await _ids(
                conn,
                "UPDATE mail SET state = 'answered', closed_at = ?, hold = NULL WHERE id = ?"
                " AND state IN ('delivered', 'read') AND kind = 'request' RETURNING id",
                (now, request.id),
            ):
                continue
            answer = await _answer(conn, request, me, turn_id, final_row, text, landed.chain, now)
            landed.answered.append(request.id)
            landed.answers.append(answer)
    if left:
        await conn.execute(
            "UPDATE mail SET state = 'read', read_at = ?"
            f" WHERE id IN ({_marks(left)}) AND state = 'delivered' AND kind = 'request'",
            (now, *(request.id for request in left)),
        )
        landed.waiting = [request.id for request in left]
    if orphaned:
        await conn.execute(
            "UPDATE mail SET state = 'withdrawn', reason = 'sender_deleted', closed_at = ?"
            f" WHERE id IN ({_marks(orphaned)}) AND state IN ('delivered', 'read')"
            " AND kind = 'request'",
            (now, *orphaned),
        )
    if landed.answered or landed.waiting or sent:
        logger.info(
            "mail landed conversation=%s turn=%s requests_sent=%d answered=%d waiting=%d"
            " chain=%s",
            conversation_id,
            turn_id,
            len(sent),
            len(landed.answered),
            len(landed.waiting),
            landed.chain,
        )
    return landed


# A request still open for the rule: not returned, answered, dismissed or
# withdrawn (a returned or failed one waits for the user; the asker doesn't).
_OPEN_SUB = (
    "(s.state IN ('pending', 'delivered', 'read') OR (s.state = 'queued' AND s.hold IS NULL))"
)
# A closing piece of the waiting request w.request_id: an answer or notice to
# the chat answering it about one of its sub-requests (a reminder never is).
_CLOSING = (
    "m.request_id = w.sub_id AND m.recipient_id = {chat} AND m.kind IN ('answer', 'notice')"
    " AND COALESCE(m.reason, '') NOT IN ('reminder', 'taken_back')"
)


async def _settled(conn: aiosqlite.Connection, conversation_id: str, request_id: str) -> bool:
    """Whether every sub-request of ``request_id`` is closed and every
    closing piece of it seen (read, dismissed or withdrawn) — by the time
    ``land_turn`` asks, what the landing turn carried is read."""
    async with conn.execute(
        "SELECT (SELECT COUNT(*) FROM mail_waits w JOIN mail s ON s.id = w.sub_id"
        f" WHERE w.request_id = :r AND {_OPEN_SUB})"
        " + (SELECT COUNT(*) FROM mail_waits w JOIN mail m"
        f" ON {_CLOSING.format(chat=':chat')}"
        " WHERE w.request_id = :r AND m.state NOT IN ('read', 'dismissed', 'withdrawn')) AS n",
        {"r": request_id, "chat": conversation_id},
    ) as cursor:
        row = await cursor.fetchone()
    return int(row["n"]) == 0


async def _chat_of(conn: aiosqlite.Connection, conversation_id: str) -> Chat:
    async with conn.execute(
        "SELECT id, project_number, title FROM conversations WHERE id = ?", (conversation_id,)
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise LookupError("conversation not found")
    return _chat(row)


# The answer a turn gives with no text of its own, by how it ended
# (``messages.turn_end``); ``{title}``, the answering chat's. An answering
# turn's changes are always proposals (it carries the request).
ANSWER_EMPTY_TEXT = "({title} finished without writing an answer.)"
ANSWER_CHANGES_LIMIT_TEXT = (
    "({title} stopped at its limit on file changes without writing an answer; the changes it"
    " proposed are kept for the user to apply.)"
)
ANSWER_PROPOSAL_REPEATED_TEXT = (
    "({title} stopped after proposing the same file change again, without writing an answer;"
    " the changes it proposed are kept for the user to apply.)"
)
ANSWER_STEP_LIMIT_TEXT = (
    "({title} stopped at its step limit without writing an answer; the changes it proposed are"
    " kept for the user to apply.)"
)
ANSWER_MESSAGES_LIMIT_TEXT = "({title} stopped at its message limit without writing an answer.)"
_KEPT_ANSWERS = {
    "changes_limit": ANSWER_CHANGES_LIMIT_TEXT,
    "proposal_repeated": ANSWER_PROPOSAL_REPEATED_TEXT,
    "step_limit": ANSWER_STEP_LIMIT_TEXT,
    "messages_limit": ANSWER_MESSAGES_LIMIT_TEXT,
}


def answer_stand_in(title: str, *, kept: bool, end: str | None = None) -> str:
    """The answer a turn gives with no text of its own: empty, or ended
    kept — ``end``, its ``turn_end`` (the change limit's when not given)."""
    if kept:
        return _KEPT_ANSWERS.get(end or "", ANSWER_CHANGES_LIMIT_TEXT).format(title=title)
    return ANSWER_EMPTY_TEXT.format(title=title)


def clip_answer(content: str) -> str:
    """An answer's text: the first 64,000 characters, marked when cut."""
    if len(content) <= TEXT_MAX_CHARS:
        return content
    return f"{content[:TEXT_MAX_CHARS]}\n{ANSWER_CLIPPED}"


async def _answer_text(
    conn: aiosqlite.Connection, conversation_id: str, turn_id: str, title: str
) -> tuple[str, str | None]:
    """The landing turn's final text as an answer, and the row it comes
    from: its answer row's content (clipped); with no answer row, its kept
    end's stand-in (by ``turn_end``); an empty answer's stand-in otherwise."""
    async with conn.execute(
        "SELECT id, content FROM messages WHERE conversation_id = ? AND turn_id = ? AND id <> ?"
        " AND role = 'assistant' AND tool_calls IS NULL ORDER BY created_at DESC, rowid DESC"
        " LIMIT 1",
        (conversation_id, turn_id, turn_id),
    ) as cursor:
        row = await cursor.fetchone()
    if row is not None:
        content = row["content"] or ""
        text = clip_answer(content) if content.strip() else answer_stand_in(title, kept=False)
        return text, row["id"]
    async with conn.execute(
        "SELECT id, turn_end FROM messages WHERE conversation_id = ? AND turn_id = ?"
        " AND turn_end IS NOT NULL ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (conversation_id, turn_id),
    ) as cursor:
        kept = await cursor.fetchone()
    if kept is not None:
        return answer_stand_in(title, kept=True, end=kept["turn_end"]), kept["id"]
    return answer_stand_in(title, kept=False), None


async def _answer(
    conn: aiosqlite.Connection,
    request: Piece,
    me: Chat,
    turn_id: str,
    final_row: str | None,
    text: str,
    chain: str | None,
    now: str,
) -> str:
    """Queue ``request``'s answer to its asker, from the chat ``me`` that
    answered it in ``turn_id``."""
    asker = await _chat_of(conn, request.sender_id or "")
    mail_id, _ = await _insert(
        conn,
        project_id=request.project_id,
        owner_uid=request.owner_uid,
        kind=ANSWER,
        state=QUEUED,
        sender_id=me.id,
        sender_number=me.number,
        sender_title=me.title,
        recipient_id=asker.id,
        recipient_number=asker.number,
        recipient_title=asker.title,
        sender_turn_id=turn_id,
        sender_message_id=final_row,
        request_id=request.id,
        request_number=request.number,
        chain_id=chain,
        text=text,
        created_at=now,
        queued_at=now,
    )
    return mail_id


# First words when the user's turn had no text of its own.
PASSED_ON = "Passed on notes from other chats"
FILES_ONLY = "Sent files without a message"


def first_words(content: str, targets: Sequence[Piece], carried: bool) -> str:
    """What a chain is called: the user's typed text as a title is, or with
    none, the question it answers, what it passed on or that it held only
    files."""
    typed = _sanitized(content)
    if typed:
        return typed
    if targets:
        words = f"Answer to {targets[0].sender_title or 'another chat'}'s question"
    else:
        words = PASSED_ON if carried else FILES_ONLY
    return words[:TITLE_MAX_CHARS].strip()


async def _start_chain(
    conn: aiosqlite.Connection,
    conversation_id: str,
    turn_id: str,
    targets: Sequence[Piece],
    carried: bool,
    now: str,
    *,
    budget: int = HOP_BUDGET,
    changes_allowed: int = CHANGES_ALLOWED,
) -> str:
    async with conn.execute(
        "SELECT c.project_id, c.user_uid, m.content FROM conversations c"
        " LEFT JOIN messages m ON m.id = ? AND m.conversation_id = c.id WHERE c.id = ?",
        (turn_id, conversation_id),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None or row["project_id"] is None:
        raise LookupError("not a project chat")
    chain_id = uuid4().hex
    await conn.execute(
        "INSERT INTO mail_chains (id, project_id, owner_uid, started_in, first_words, created_at,"
        " budget, changes_allowed) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            chain_id,
            row["project_id"],
            row["user_uid"],
            turn_id,
            codec.seal(row["project_id"], first_words(row["content"] or "", targets, carried)),
            now,
            budget,
            changes_allowed,
        ),
    )
    await conn.execute("UPDATE messages SET chain_id = ? WHERE id = ?", (chain_id, turn_id))
    return chain_id


# --- notices -------------------------------------------------------------------


def _notice_reason(reason: str) -> str:
    if reason in (DISMISSED_NOTICE, RECIPIENT_DELETED, TAKEN_BACK):
        return reason
    if reason.startswith(FAILED_PREFIX) and reason[len(FAILED_PREFIX) :] in FAILURE_CODES:
        return reason
    raise ValueError(f"no notice about {reason!r}")


async def notify(
    conn: aiosqlite.Connection, request: Piece, reason: str, *, now: str | None = None
) -> str | None:
    """Queue a notice about ``request`` to its asker, in the caller's
    transaction: ``dismissed``, ``recipient_deleted``, ``failed:<code>`` or
    ``taken_back``. From the app: its sender snapshot is the chat the
    request went to, its chain the request's. It closes the request for the
    asker, so when the asker sent it while answering another request it is
    a closing piece of that one — all but ``taken_back``, which only
    informs (the asker keeps the answer it had). None — nothing stored —
    when the asker is gone."""
    if request.kind != REQUEST:
        raise ValueError("a notice is about a request")
    _notice_reason(reason)
    if request.sender_id is None:
        return None
    async with conn.execute(
        "SELECT id, project_number, title FROM conversations WHERE id = ? AND user_uid = ?",
        (request.sender_id, request.owner_uid),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return None
    try:
        asker = _chat(row)
    except keyring.ProjectLocked:
        # A locked chat's delete: the title as stored, unsanitized; ``wire`` sanitizes on read.
        asker = Chat(row["id"], int(row["project_number"]), row.raw("title"))
    now = now or _now()
    mail_id, _ = await _insert(
        conn,
        project_id=request.project_id,
        owner_uid=request.owner_uid,
        kind=NOTICE,
        state=QUEUED,
        reason=reason,
        sender_number=request.recipient_number,
        sender_title=request.recipient_title,
        recipient_id=asker.id,
        recipient_number=asker.number,
        recipient_title=asker.title,
        request_id=request.id,
        request_number=request.number,
        chain_id=request.chain_id,
        text="",
        created_at=now,
        queued_at=now,
    )
    logger.info(
        "mail notice %s about request=%s reason=%s to conversation=%s",
        mail_id,
        request.id,
        reason,
        asker.id,
    )
    return mail_id


async def remind(
    conn: aiosqlite.Connection,
    conversation_id: str,
    request_id: str,
    *,
    restate: bool = True,
    now: str | None = None,
) -> str | None:
    """Store a reminder of the request ``request_id`` that this chat took
    up and has not answered (``read``), inside the start row's insert
    transaction, for the caller to claim there (``claim_carried``): a
    notice queued to the chat with the request's snapshots and, when
    ``restate``, its text, sorted where the request arrived — the bytes
    ``unsent_reminder`` planned. A reminder never waits: its carrying turn
    taken back, it is withdrawn, and the next turn for the request makes
    another. None when the request no longer waits here."""
    if not conn.in_transaction:
        raise RuntimeError("a reminder is stored in the transaction that claims it")
    found = await _pieces(
        conn,
        f"{_PIECE} WHERE id = ? AND recipient_id = ? AND kind = 'request' AND state = 'read'",
        (request_id, conversation_id),
    )
    if not found:
        return None
    reminder = unsent_reminder(
        found[0], restate=restate, unanswered=await unanswered(conn, request_id)
    )
    mail_id, _ = await _insert(
        conn,
        project_id=reminder.project_id,
        owner_uid=reminder.owner_uid,
        kind=NOTICE,
        state=QUEUED,
        reason=REMINDER,
        sender_number=reminder.sender_number,
        sender_title=reminder.sender_title,
        recipient_id=reminder.recipient_id,
        recipient_number=reminder.recipient_number,
        recipient_title=reminder.recipient_title,
        request_id=reminder.request_id,
        request_number=reminder.request_number,
        chain_id=reminder.chain_id,
        call_id=reminder.call_id,
        text=reminder.text,
        created_at=now or _now(),
        queued_at=reminder.queued_at,
    )
    return mail_id


# --- what a turn carries -------------------------------------------------------


_PIECE = "SELECT * FROM mail"
_ARRIVAL = " ORDER BY queued_at, number"
_M_ARRIVAL = " ORDER BY m.queued_at, m.number"


async def _pieces(
    conn: aiosqlite.Connection, sql: str, params: Any, *, sealed: bool = False
) -> list[Piece]:
    async with conn.execute(sql, params) as cursor:
        rows = await cursor.fetchall()
    return await _about(conn, [Piece.from_row(row, sealed=sealed) for row in rows])


async def _about(conn: aiosqlite.Connection, pieces: list[Piece]) -> list[Piece]:
    """``pieces`` with each notice's ``about_id``: the chat of its project
    holding the number it names (a chat number is never reused, and a chat
    never changes project)."""
    wanted = {
        (p.owner_uid, p.project_id, p.sender_number)
        for p in pieces
        if p.kind == NOTICE and p.sender_number is not None
    }
    if not wanted:
        return pieces
    projects = sorted({project for _, project, _ in wanted})
    async with conn.execute(
        "SELECT id, user_uid, project_id, project_number FROM conversations"
        f" WHERE project_id IN ({_marks(projects)})",
        projects,
    ) as cursor:
        found = {
            (row["user_uid"], row["project_id"], row["project_number"]): row["id"]
            for row in await cursor.fetchall()
        }
    return [
        replace(p, about_id=found.get((p.owner_uid, p.project_id, p.sender_number)))
        if p.kind == NOTICE
        else p
        for p in pieces
    ]


def _arrival(piece: Piece) -> tuple[str, int]:
    return (piece.queued_at or "", piece.number)


# Not a closing piece of a request the chat is answering, nor a reminder (a
# taken-back notice never closes anything).
_ORDINARY = (
    "(COALESCE(m.reason, '') = 'taken_back' OR (COALESCE(m.reason, '') <> 'reminder'"
    " AND NOT EXISTS (SELECT 1 FROM mail_waits w"
    " JOIN mail r ON r.id = w.request_id WHERE w.sub_id = m.request_id"
    " AND r.recipient_id = m.recipient_id AND r.state IN ('delivered', 'read'))))"
)


async def waiting(conn: aiosqlite.Connection, conversation_id: str) -> list[Piece]:
    """What the chat's next user-started turn carries whatever it was
    started for, in arrival order: its queued notes, answers and notices —
    save the closing pieces of a request it is answering, which ride only a
    turn that targets that request. A request never rides a turn not
    started for it."""
    return await _pieces(
        conn,
        f"{_PIECE} m WHERE m.recipient_id = ? AND m.state = 'queued'"
        f" AND m.kind IN ('note', 'answer', 'notice') AND {_ORDINARY}{_M_ARRIVAL}",
        (conversation_id,),
    )


async def closing(
    conn: aiosqlite.Connection, conversation_id: str, request_ids: Sequence[str]
) -> list[Piece]:
    """The queued closing pieces of the requests ``request_ids`` this chat
    is answering: answers and notices to it about their sub-requests, in
    arrival order."""
    if not request_ids:
        return []
    return await _pieces(
        conn,
        f"{_PIECE} m WHERE m.state = 'queued' AND EXISTS (SELECT 1 FROM mail_waits w"
        f" WHERE w.request_id IN ({_marks(request_ids)}) AND {_CLOSING.format(chat='?')})"
        f"{_M_ARRIVAL}",
        (*request_ids, conversation_id),
    )


class CarryRefused(Exception):
    """A piece the user asked a turn to carry can't be. ``code``:
    ``not_found`` (no request of the owner's addressed to this chat),
    ``not_a_request`` (a note — one sent asking for an answer before
    requests existed included), ``not_sent`` (its sender's reply is still
    running), ``in_progress`` (a turn is carrying it now), ``answered``,
    ``dismissed`` or ``withdrawn``; at the claim, ``unavailable`` (taken,
    dismissed or withdrawn since the plan)."""

    def __init__(self, code: str, mail_id: str, piece: Piece | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.mail_id = mail_id
        self.piece = piece


_REFUSED_STATE = {PENDING: "not_sent", DELIVERED: "in_progress"}


@dataclass(frozen=True, slots=True)
class Plan:
    """What a user turn carries and targets. ``targets``: the requests it
    targets — each carried request still ``queued`` (any hold), and each
    ``read`` one whose closing pieces it carries. ``pieces``: what the
    targets need carried, in the order they render — each queued request,
    each read one's queued closing pieces, and a reminder (unsent; stored
    at the claim) for each read one: restating it when its carrying row is
    behind the compaction cutoff, else pointing at it — so every target is
    among what the turn carries, and its rendering says what it answers
    (``answer_line``) from snapshots alone. ``riding``:
    the chat's other waiting mail (``waiting``), which rides as far as it
    fits."""

    targets: tuple[Piece, ...] = ()
    pieces: tuple[Piece, ...] = ()
    riding: tuple[Piece, ...] = ()

    @property
    def target_ids(self) -> list[str]:
        return [piece.id for piece in self.targets]

    @property
    def required(self) -> frozenset[str]:
        """The pieces the claim must take, or the turn ends: its queued requests."""
        return frozenset(p.id for p in self.targets if p.state == QUEUED)


async def plan(
    conn: aiosqlite.Connection,
    conversation_id: str,
    carry: Sequence[str] = (),
    *,
    owner_uid: str,
) -> Plan:
    """The plan of the chat's next user turn, which carries ``carry`` (the
    Answer, Answer with a note… and Send now of a waiting request): each
    must be a request to this chat, ``queued`` (the turn carries it) or
    ``read`` (it carries its closing pieces), else ``CarryRefused``. With
    no ``carry`` it targets nothing and carries only ``waiting``."""
    targets: list[Piece] = []
    for mail_id in dict.fromkeys(carry):
        piece = await owned(conn, mail_id, owner_uid)
        if piece is None or piece.recipient_id != conversation_id:
            raise CarryRefused("not_found", mail_id)
        if piece.kind != REQUEST:
            raise CarryRefused("not_a_request", mail_id, piece)
        if piece.state not in (QUEUED, READ):
            raise CarryRefused(_REFUSED_STATE.get(piece.state, piece.state), mail_id, piece)
        targets.append(piece)
    needed: list[Piece] = [piece for piece in targets if piece.state == QUEUED]
    for piece in (piece for piece in targets if piece.state == READ):
        arrived = await closing(conn, conversation_id, [piece.id])
        known = {p.id for p in needed}
        needed += [p for p in arrived if p.id not in known]
        restate = await behind_cutoff(conn, conversation_id, piece)
        needed.append(
            unsent_reminder(piece, restate=restate, unanswered=await unanswered(conn, piece.id))
        )
    taken = {piece.id for piece in needed}
    riding = [piece for piece in await waiting(conn, conversation_id) if piece.id not in taken]
    return Plan(tuple(targets), tuple(sorted(needed, key=_arrival)), tuple(riding))


async def behind_cutoff(conn: aiosqlite.Connection, conversation_id: str, request: Piece) -> bool:
    """Whether the model can no longer read ``request`` where it was
    carried: its carrying row gone, or summarized (at or before the chat's
    compaction cutoff)."""
    if request.delivered_in_message_id is None:
        return True
    async with conn.execute(
        "SELECT c.summary, cut.created_at AS cut_at, cut.rowid AS cut_row,"
        " carrier.created_at AS row_at, carrier.rowid AS row_row FROM conversations c"
        " LEFT JOIN messages cut ON cut.id = c.summary_upto_message_id"
        " AND cut.conversation_id = c.id"
        " LEFT JOIN messages carrier ON carrier.id = ? AND carrier.conversation_id = c.id"
        " WHERE c.id = ?",
        (request.delivered_in_message_id, conversation_id),
    ) as cursor:
        found = await cursor.fetchone()
    if found is None or found["row_at"] is None:
        return True
    if not found["summary"] or found["cut_at"] is None:
        return False
    return (found["row_at"], found["row_row"]) <= (found["cut_at"], found["cut_row"])


def _leaving_out(pieces: Sequence[Piece], room: int) -> list[Piece] | None:
    """``pieces`` (arrival order) in ``room`` with each answer or restating
    reminder that doesn't fit ``LEFT_OUT`` — kept whole in arrival order
    while they fit — or None when even their labels don't fit beside the
    rest (a queued request is never left out: it is the question)."""
    trial = list(pieces)
    shortened: list[int] = []
    for i, piece in enumerate(pieces):
        if piece.kind in (ANSWER, NOTICE) and _has_body(piece):
            stand_in = replace(piece, hold=LEFT_OUT)
            if rendered_tokens([stand_in]) < rendered_tokens([piece]):
                trial[i] = stand_in
                shortened.append(i)
    if rendered_tokens(trial) > room:
        return None
    for i in shortened:
        whole = [*trial[:i], pieces[i], *trial[i + 1 :]]
        if rendered_tokens(whole) <= room:
            trial = whole
    return trial


def select_carried(plan: Plan, room: int) -> list[Piece] | None:
    """What a turn with ``plan`` carries in ``room`` tokens, in render
    order: everything its targets need — an arrived answer or a restated
    question too long to fit left out, its label saying so
    (``_leaving_out``) — then the longest leading run of the rest (arrival
    order) that still fits. None when what the targets need doesn't fit
    even so. With nothing the targets need, ``select_fitting`` in one pass;
    otherwise a binary search over the riding prefixes (adding a piece only
    adds a block and lengthens later fences, so the size grows with the
    prefix)."""
    chosen = list(plan.pieces)
    if not chosen:
        return select_fitting(sorted(plan.riding, key=_arrival), room)
    if rendered_tokens(chosen) > room:
        fitted = _leaving_out(chosen, room)
        if fitted is None:
            return None
        chosen = fitted
    riding = list(plan.riding)
    low, high = 0, len(riding)
    while low < high:
        mid = (low + high + 1) // 2
        if rendered_tokens(sorted([*chosen, *riding[:mid]], key=_arrival)) <= room:
            low = mid
        else:
            high = mid - 1
    return sorted([*chosen, *riding[:low]], key=_arrival)


async def claim(
    conn: aiosqlite.Connection,
    conversation_id: str,
    start_row_id: str,
    ids: Sequence[str],
    *,
    now: str | None = None,
) -> list[str]:
    """Carry ``ids`` in the turn whose start row is ``start_row_id``, inside
    the insert transaction that wrote that row (so the conditions see every
    committed change): the ones still queued to this chat become
    ``delivered``, their hold cleared. Returns those claimed, in the given
    order; a piece dismissed or withdrawn meanwhile is simply not carried."""
    if not ids:
        return []
    claimed = set(
        await _ids(
            conn,
            "UPDATE mail SET state = 'delivered', hold = NULL, delivered_in_message_id = ?,"
            f" delivered_at = ? WHERE id IN ({_marks(ids)}) AND recipient_id = ?"
            " AND state = 'queued' RETURNING id",
            (start_row_id, now or _now(), *ids, conversation_id),
        )
    )
    return [mail_id for mail_id in ids if mail_id in claimed]


async def claim_carried(
    conn: aiosqlite.Connection,
    conversation_id: str,
    start_row_id: str,
    pieces: Sequence[Piece],
    *,
    required: Collection[str] = (),
    now: str | None = None,
) -> list[str]:
    """Carry what a plan chose (``select_carried``) in the turn whose start
    row is ``start_row_id``, inside its insert transaction: each unsent
    reminder stored (``remind``), then everything claimed (``claim``), what
    was chosen ``LEFT_OUT`` held so. ``CarryRefused("unavailable")`` when a
    piece of ``required`` (the plan's queued requests) was not claimed —
    the caller rolls the transaction back; any other piece gone meanwhile
    simply doesn't ride. Returns the ids claimed."""
    now = now or _now()
    ids: list[str] = []
    left_out: list[str] = []
    for piece in pieces:
        mail_id: str | None = piece.id
        if not mail_id and piece.reminder and piece.request_id:
            mail_id = await remind(
                conn, conversation_id, piece.request_id, restate=bool(piece.text), now=now
            )
        if not mail_id:
            continue
        ids.append(mail_id)
        if piece.hold == LEFT_OUT:
            left_out.append(mail_id)
    claimed = await claim(conn, conversation_id, start_row_id, ids, now=now)
    missing = [mail_id for mail_id in required if mail_id not in claimed]
    if missing:
        raise CarryRefused("unavailable", missing[0])
    held = [mail_id for mail_id in left_out if mail_id in claimed]
    if held:
        await conn.execute(
            f"UPDATE mail SET hold = ? WHERE id IN ({_marks(held)})"
            " AND delivered_in_message_id = ? AND state = 'delivered'",
            (LEFT_OUT, *held, start_row_id),
        )
    return claimed


async def carried_by(conn: aiosqlite.Connection, conversation_id: str) -> dict[str, list[Piece]]:
    """Every piece linked to a start row of the chat, by that row's id, in
    arrival order — one query for the whole history, frozen copies on a
    fork's copied rows included (``_copies``). Whatever the piece's state:
    rendering never reads it."""
    grouped: dict[str, list[Piece]] = {}
    for piece in await _pieces(
        conn,
        f"{_PIECE} WHERE recipient_id = ? AND delivered_in_message_id IS NOT NULL{_ARRIVAL}",
        (conversation_id,),
    ):
        grouped.setdefault(piece.delivered_in_message_id or "", []).append(piece)
    for piece in await _copies(conn, f"{_COPY} WHERE m.conversation_id = ?", (conversation_id,)):
        grouped.setdefault(piece.delivered_in_message_id or "", []).append(piece)
    return grouped


# A fork's frozen pieces (M18): a mail row's render and wire fields on a
# copied start row, with no id leading back into live mail, so no lifecycle
# statement here (answer, withdraw, return, sweep) can reach one.
_COPY = (
    "SELECT k.*, c.project_id AS project_id, c.user_uid AS owner_uid FROM mail_copies k"
    " JOIN messages m ON m.id = k.message_id JOIN conversations c ON c.id = m.conversation_id"
)
_COPY_FIELDS = (
    "number", "kind", "state", "hold", "reason", "asked", "sender_number", "sender_title",
    "recipient_number", "recipient_title", "request_number", "text", "created_at",
    "queued_at", "delivered_at", "read_at", "closed_at",
)


async def _copies(conn: aiosqlite.Connection, where: str, params: Any) -> list[Piece]:
    async with conn.execute(f"{where} ORDER BY k.message_id, k.position", params) as cursor:
        rows = await cursor.fetchall()
    return await _about(
        conn,
        [
            Piece(
                id=row["id"],
                number=int(row["number"]),
                kind=row["kind"],
                state=row["state"],
                hold=row["hold"],
                reason=row["reason"],
                asked=bool(row["asked"]),
                sender_id=None,
                sender_number=row["sender_number"],
                sender_title=row["sender_title"],
                recipient_id=None,
                recipient_number=int(row["recipient_number"]),
                recipient_title=row["recipient_title"],
                request_number=row["request_number"],
                text=row["text"],
                sender_turn_id=None,
                sender_message_id=None,
                call_id=None,
                delivered_in_message_id=row["message_id"],
                created_at=row["created_at"],
                queued_at=row["queued_at"],
                delivered_at=row["delivered_at"],
                read_at=row["read_at"],
                closed_at=row["closed_at"],
                project_id=row["project_id"] or "",
                owner_uid=row["owner_uid"],
            )
            for row in rows
        ],
    )


async def copy_carried(
    conn: aiosqlite.Connection, source_id: str, row_map: Mapping[str, str]
) -> int:
    """Freeze the pieces the source's start rows in ``row_map`` (source id →
    copied id) carried onto their copies, raw bodies and snapshots as they
    stand, in the order the source's model saw them. Returns how many."""
    carried = await carried_by(conn, source_id)
    rows: list[tuple[Any, ...]] = []
    for start_id, pieces in carried.items():
        if start_id not in row_map:
            continue
        for position, piece in enumerate(pieces):
            rows.append(
                (uuid4().hex, row_map[start_id], position)
                + tuple(
                    int(piece.asked)
                    if name == "asked"
                    else codec.seal(piece.project_id, getattr(piece, name))
                    if name in _SEALED
                    else getattr(piece, name)
                    for name in _COPY_FIELDS
                )
            )
    if rows:
        columns = ("id", "message_id", "position", *_COPY_FIELDS)
        await conn.executemany(
            f"INSERT INTO mail_copies ({', '.join(columns)}) VALUES ({_marks(columns)})", rows
        )
    return len(rows)


async def fork_open_mail(
    conn: aiosqlite.Connection, source_id: str, turn_ids: Collection[str]
) -> tuple[bool, bool]:
    """Whether the source's turns ``turn_ids`` (what a fork copies) leave a
    request open across the copy: ``sent`` — one they sent whose answer or
    notice none of them carried; ``received`` — one they carried that none
    of them answered. Decided once, at the fork."""
    if not turn_ids:
        return False, False
    turns = list(turn_ids)
    carried = await carried_by(conn, source_id)
    pieces = [piece for turn in turns for piece in carried.get(turn, [])]
    closed = {p.request_number for p in pieces if p.kind in (ANSWER, NOTICE) and not p.reminder}
    received = {p.number for p in pieces if p.kind == REQUEST}
    received |= {p.request_number for p in pieces if p.reminder}
    async with conn.execute(
        "SELECT kind, number, request_number FROM mail WHERE sender_id = ?"
        f" AND kind IN ('request', 'answer') AND sender_turn_id IN ({_marks(turns)})",
        (source_id, *turns),
    ) as cursor:
        sent_rows = await cursor.fetchall()
    sent = {row["number"] for row in sent_rows if row["kind"] == REQUEST}
    answered = {row["request_number"] for row in sent_rows if row["kind"] == ANSWER}
    return bool(sent - closed), bool(received - answered)


async def owned_copy(conn: aiosqlite.Connection, copy_id: str, owner_uid: str) -> Piece | None:
    """``owner_uid``'s frozen piece ``copy_id`` (a fork's), or None."""
    pieces = await _copies(conn, f"{_COPY} WHERE k.id = ? AND c.user_uid = ?", (copy_id, owner_uid))
    return pieces[0] if pieces else None


async def relayed_context(
    conn: aiosqlite.Connection, conversation_id: str, *, excluding: str | None = None
) -> bool:
    """Whether the chat's history or summary holds another chat's words: a
    piece still linked to a start row of the chat, ``excluding`` the running
    turn's — whatever its state: one a kill left ``delivered`` is in the
    history like any other. The link stays
    while the carrying turn does — compaction deletes no row, and Undo is
    refused behind a summary — and taking the turn back clears it. A fork's
    frozen copy counts too: it is never in flight."""
    async with conn.execute(
        "SELECT 1 FROM mail WHERE recipient_id = ? AND delivered_in_message_id IS NOT NULL"
        " AND delivered_in_message_id IS NOT ?"
        " UNION ALL SELECT 1 FROM mail_copies k JOIN messages m ON m.id = k.message_id"
        " WHERE m.conversation_id = ? AND k.message_id IS NOT ? LIMIT 1",
        (conversation_id, excluding, conversation_id, excluding),
    ) as cursor:
        return await cursor.fetchone() is not None


# --- taking back ---------------------------------------------------------------


async def return_carried(
    conn: aiosqlite.Connection,
    turn_ids: Sequence[str],
    *,
    withdrawn: Collection[str] = (),
    returned: bool = True,
    now: str | None = None,
) -> list[str]:
    """Put back to wait what the turns started by ``turn_ids`` carried, when
    they are stopped, ended early, undone or swept — inside the caller's
    transaction and BEFORE their start rows are deleted (the delete clears
    the link), after ``withdraw_sent`` for the same turns. Only
    ``delivered`` and ``read`` pieces move; they lose their link and read
    time. One whose sender chat was deleted since is withdrawn instead
    (``sender_deleted``), as the delete withdrew what that chat had sent and
    nothing had carried, and so is a reminder (the next turn for its
    request makes another). ``returned`` (the user's own taking back) holds
    requests, answers and closing notices from automatic dispatch; a note
    is never held.

    A request one of these turns answered, whose answer this same take-back
    withdrew at its asker (``withdrawn``: the ids ``withdraw_sent`` returned),
    waits again: for the user (``queued``, held likewise) when one of these
    turns carried it; ``read`` when the turn that carried it stays (these
    turns carried only its closing pieces, which go back with the rest), so
    it is never shown twice. An answered request whose answer the asker
    already has stays answered, and so does one whose answer went with the
    asker's own Undo of the turn that asked it: its question is gone.
    Returns the ids moved, either way."""
    if not turn_ids:
        return []
    now = now or _now()
    marks = _marks(turn_ids)
    orphaned = await _ids(
        conn,
        "UPDATE mail SET state = 'withdrawn', reason = 'sender_deleted', closed_at = ?,"
        " delivered_in_message_id = NULL, delivered_at = NULL, read_at = NULL"
        f" WHERE delivered_in_message_id IN ({marks}) AND state IN ('delivered', 'read')"
        f" AND kind IN ('note', 'request') AND {_SENDER_GONE} RETURNING id",
        (now, *turn_ids),
    )
    reminders = await _ids(
        conn,
        "UPDATE mail SET state = 'withdrawn', closed_at = ?, delivered_in_message_id = NULL,"
        " delivered_at = NULL, read_at = NULL"
        f" WHERE delivered_in_message_id IN ({marks}) AND state IN ('delivered', 'read')"
        " AND kind = 'notice' AND reason = 'reminder' RETURNING id",
        (now, *turn_ids),
    )
    requeued = await _ids(
        conn,
        "UPDATE mail SET state = 'queued', delivered_in_message_id = NULL, delivered_at = NULL,"
        " read_at = NULL, hold = CASE WHEN ? AND (kind IN ('request', 'answer')"
        " OR (kind = 'notice' AND request_id IS NOT NULL)) THEN 'returned' ELSE NULL END"
        f" WHERE delivered_in_message_id IN ({marks})"
        " AND state IN ('delivered', 'read') RETURNING id",
        (1 if returned else 0, *turn_ids),
    )
    taken = list(withdrawn)
    unanswered: dict[str, str | None] = {}
    if taken:
        async with conn.execute(
            "SELECT r.id, r.delivered_in_message_id FROM mail r JOIN mail a ON a.request_id = r.id"
            f" WHERE a.kind = 'answer' AND a.sender_turn_id IN ({marks})"
            f" AND a.state = 'withdrawn' AND a.id IN ({_marks(taken)})"
            " AND r.kind = 'request' AND r.state = 'answered' AND r.sender_id IS NOT NULL"
            " AND NOT EXISTS (SELECT 1 FROM mail b WHERE b.request_id = r.id"
            " AND b.kind = 'answer' AND b.state IN ('queued', 'delivered', 'read'))",
            (*turn_ids, *taken),
        ) as cursor:
            unanswered = {
                row["id"]: row["delivered_in_message_id"] for row in await cursor.fetchall()
            }
    carried_here = [i for i, link in unanswered.items() if link in turn_ids]
    carried_before = [i for i, link in unanswered.items() if link not in turn_ids]
    again: list[str] = []
    if carried_here:
        again += await _ids(
            conn,
            "UPDATE mail SET state = 'queued', delivered_in_message_id = NULL,"
            " delivered_at = NULL, read_at = NULL, closed_at = NULL,"
            " hold = CASE WHEN ? THEN 'returned' ELSE NULL END"
            f" WHERE id IN ({_marks(carried_here)}) AND state = 'answered' AND kind = 'request'"
            " RETURNING id",
            (1 if returned else 0, *carried_here),
        )
    if carried_before:
        again += await _ids(
            conn,
            "UPDATE mail SET state = 'read', read_at = COALESCE(read_at, ?), closed_at = NULL"
            f" WHERE id IN ({_marks(carried_before)}) AND state = 'answered' AND kind = 'request'"
            " RETURNING id",
            (now, *carried_before),
        )
    return orphaned + reminders + requeued + again


# A chat sender that has been deleted (a notice's sender snapshot is the chat
# it is about, so only notes and requests are asked).
_SENDER_GONE = "sender_id IS NULL AND sender_number IS NOT NULL"


def sender_gone(piece: Piece) -> bool:
    """Whether ``piece`` was sent by a chat that has since been deleted."""
    return piece.kind in _SENT and piece.sender_id is None and piece.sender_number is not None


async def withdraw_sent(
    conn: aiosqlite.Connection,
    conversation_id: str,
    turn_ids: Sequence[str],
    *,
    reason: str,
    now: str | None = None,
) -> list[str]:
    """Withdraw what the turns started by ``turn_ids`` sent, inside the
    caller's transaction, keyed on the plain turn ids; ``reason`` is the
    end's code. Notes and requests nothing has carried yet (``pending``:
    the turn never landed; ``queued``: undone after it did); requests being
    answered (``delivered`` or ``read``: only their state changes, never
    the bytes they rendered); the answers and notices queued to this chat
    about the requests they sent, so nothing arrives for a question the
    history no longer holds; and the answers they gave that are still
    queued at their askers (``return_carried`` then puts those requests
    back to wait). A note, answer or notice already carried stays: a
    running turn's prefix never changes under it."""
    if not turn_ids:
        return []
    reason = _check_reason(reason)
    now = now or _now()
    marks = _marks(turn_ids)
    mine = (conversation_id, *turn_ids)
    withdrawn = await _ids(
        conn,
        "UPDATE mail SET state = 'withdrawn', reason = ?, closed_at = ?"
        f" WHERE sender_id = ? AND sender_turn_id IN ({marks})"
        " AND state IN ('pending', 'queued') AND kind IN ('note', 'request') RETURNING id",
        (reason, now, *mine),
    )
    withdrawn += await _ids(
        conn,
        "UPDATE mail SET state = 'withdrawn', reason = ?, closed_at = ?"
        f" WHERE sender_id = ? AND sender_turn_id IN ({marks})"
        " AND state IN ('delivered', 'read') AND kind = 'request' RETURNING id",
        (reason, now, *mine),
    )
    asked = await _ids(
        conn,
        f"SELECT id FROM mail WHERE sender_id = ? AND sender_turn_id IN ({marks})"
        " AND kind = 'request'",
        mine,
    )
    if asked:
        withdrawn += await _ids(
            conn,
            "UPDATE mail SET state = 'withdrawn', reason = ?, closed_at = ?"
            f" WHERE recipient_id = ? AND request_id IN ({_marks(asked)})"
            " AND state = 'queued' AND kind IN ('answer', 'notice') RETURNING id",
            (reason, now, conversation_id, *asked),
        )
    withdrawn += await _ids(
        conn,
        "UPDATE mail SET state = 'withdrawn', reason = ?, closed_at = ?"
        f" WHERE sender_id = ? AND sender_turn_id IN ({marks})"
        " AND state = 'queued' AND kind = 'answer' RETURNING id",
        (reason, now, *mine),
    )
    return withdrawn


async def withdraw_deleted_chats(
    conn: aiosqlite.Connection, uid: str, chat_ids: Sequence[str], *, now: str | None = None
) -> list[str]:
    """Before ``uid``'s chats ``chat_ids`` are deleted, in the delete's
    transaction (their generations wound down first): every open piece
    addressed to them is withdrawn, ``pending`` included — an answer
    because its asker is gone, anything else because its recipient is — a
    request in every open state, ``read`` included, with a notice to its
    asker (unless the asker goes too). What they sent that nothing has
    carried yet is withdrawn, and so are their requests being answered
    elsewhere. What else they sent that was carried stays, rendered where
    it was read, and an answer they gave still reaches its asker. Returns
    the ids withdrawn."""
    if not chat_ids:
        return []
    now = now or _now()
    marks = _marks(chat_ids)
    doomed = set(chat_ids)
    to_them = await _pieces(
        conn,
        f"{_PIECE} WHERE owner_uid = ? AND recipient_id IN ({marks}) AND kind = 'request'"
        " AND state IN ('pending', 'queued', 'delivered', 'read') ORDER BY number",
        (uid, *chat_ids),
        sealed=True,
    )
    addressed = await _ids(
        conn,
        "UPDATE mail SET state = 'withdrawn', closed_at = ?, reason = CASE WHEN kind = 'answer'"
        " THEN 'asker_deleted' ELSE 'recipient_deleted' END"
        f" WHERE owner_uid = ? AND recipient_id IN ({marks})"
        " AND state IN ('pending', 'queued', 'delivered') RETURNING id",
        (now, uid, *chat_ids),
    )
    addressed += await _ids(
        conn,
        "UPDATE mail SET state = 'withdrawn', reason = 'recipient_deleted', closed_at = ?"
        f" WHERE owner_uid = ? AND recipient_id IN ({marks})"
        " AND state = 'read' AND kind = 'request' RETURNING id",
        (now, uid, *chat_ids),
    )
    sent = await _ids(
        conn,
        "UPDATE mail SET state = 'withdrawn', reason = 'sender_deleted', closed_at = ?"
        f" WHERE owner_uid = ? AND sender_id IN ({marks})"
        " AND state IN ('pending', 'queued') AND kind IN ('note', 'request') RETURNING id",
        (now, uid, *chat_ids),
    )
    sent += await _ids(
        conn,
        "UPDATE mail SET state = 'withdrawn', reason = 'sender_deleted', closed_at = ?"
        f" WHERE owner_uid = ? AND sender_id IN ({marks})"
        " AND state IN ('delivered', 'read') AND kind = 'request' RETURNING id",
        (now, uid, *chat_ids),
    )
    for request in to_them:
        if request.sender_id is not None and request.sender_id not in doomed:
            await notify(conn, request, RECIPIENT_DELETED, now=now)
    return addressed + sent


# --- the stranded belt ---------------------------------------------------------


# The carrying turns that landed: an answer row, or a row saying how the turn
# ended (the change limit's kept end).
_LANDED = (
    "SELECT DISTINCT turn_id FROM messages WHERE turn_id IN ({marks}) AND id <> turn_id"
    " AND (turn_end IS NOT NULL OR (role = 'assistant' AND tool_calls IS NULL))"
)

# The chats a sweep leaves alone: a set, or a predicate asked after the read.
Running = Callable[[str], bool] | Iterable[str]


@dataclass(frozen=True, slots=True)
class Stranded:
    """``back``: pieces no turn will land or take back, to wait again (or be
    withdrawn); ``seen``: at startup only, pieces a start row a kill left in
    the history carries — the row stays, so its model will see them."""

    back: list[Piece]
    seen: list[Piece]


async def _stranded(
    conn: aiosqlite.Connection, conversation_id: str | None, running: Running
) -> Stranded:
    from bungalow import turns  # local, so turns may import this module

    sql, params = f"{_PIECE} WHERE state = 'delivered'", ()
    if conversation_id is not None:
        sql, params = sql + " AND recipient_id = ?", (conversation_id,)
    # As stored: a locked project's mail must not stop the sweep for the rest.
    rows = await _pieces(conn, sql, params, sealed=True)
    live = running if callable(running) else set(running).__contains__
    pieces = [p for p in rows if p.recipient_id is None or not live(p.recipient_id)]
    links = sorted({p.delivered_in_message_id for p in pieces if p.delivered_in_message_id})
    landed: set[str] = set()
    if links:
        async with conn.execute(_LANDED.format(marks=_marks(links)), links) as cursor:
            landed = {row["turn_id"] for row in await cursor.fetchall()}

    def over(piece: Piece) -> bool:
        return piece.delivered_in_message_id is None or piece.delivered_in_message_id in landed

    back = [p for p in pieces if over(p)]
    if conversation_id is not None:
        return Stranded(back, [])
    left = [p for p in pieces if not over(p)]
    chats = sorted({p.recipient_id for p in left if p.recipient_id})
    unfinished = {turn_id for _, turn_id in await turns.unfinished_turns(conn, chats)}
    # An automatic start row alone is unfinished too (the startup sweep takes
    # it back with its mail); its pieces are never read on its behalf.
    pending = sorted({p.delivered_in_message_id or "" for p in left} - unfinished)
    if pending:
        unfinished |= set(
            await _ids(
                conn,
                f"SELECT id FROM messages WHERE id IN ({_marks(pending)}) AND origin = 'auto'",
                pending,
            )
        )
    return Stranded(back, [p for p in left if p.delivered_in_message_id not in unfinished])


async def stranded(
    conn: aiosqlite.Connection,
    conversation_id: str | None = None,
    *,
    running: Running = (),
) -> list[Piece]:
    """``delivered`` pieces no turn will ever land or take back — of the
    chat, or of every chat — skipping the chats ``running`` names (a live
    turn of theirs may be carrying them): the link cleared, or the carrying
    turn landed; and, across every chat (startup, nothing live), a carrying
    turn neither landed nor unfinished — a start row a kill left. A chat's
    own sweep (a pre-flight) never counts a start row as over: a live turn's
    looks the same until its first step or its answer commits. A carrying
    turn left unfinished is not stranded: the sweep of unfinished turns
    takes it back with its mail."""
    found = await _stranded(conn, conversation_id, running)
    return found.back + found.seen


async def sweep_stranded(
    conn: aiosqlite.Connection,
    conversation_id: str | None = None,
    *,
    running: Running = (),
    now: str | None = None,
) -> int:
    """Settle stranded pieces (``stranded``), inside the caller's
    transaction or a ``BEGIN IMMEDIATE`` taken and committed here — so a
    ``running`` predicate is asked with the write lock held, after the read
    (a start row is only ever written by a generation already registered).
    Each goes back to wait (a request held ``returned``), or is withdrawn
    when its recipient is gone (``recipient_deleted``) or its sender chat is
    (``sender_deleted``), or when it is a reminder (never put back). At
    startup, what a start row a kill left carries is ``read`` instead, its
    link kept: the row stays in the history and renders it, so it is never
    left an empty message. Returns the count, logged as a warning when any:
    no path should leave one. Outside a transaction, a read first: the
    write lock is taken only when it finds some, and the read is made again
    under it."""
    began = not conn.in_transaction
    if began:
        first = await _stranded(conn, conversation_id, running)
        if not (first.back or first.seen):
            return 0
        await conn.execute("BEGIN IMMEDIATE")
    try:
        found = await _stranded(conn, conversation_id, running)
        now = now or _now()
        here = [p for p in found.back if p.recipient_id is not None]
        present = [p.id for p in here if not sender_gone(p) and not p.reminder]
        orphaned = [p.id for p in here if sender_gone(p)]
        reminders = [p.id for p in here if p.reminder]
        gone = [p.id for p in found.back if p.recipient_id is None]
        seen = [p.id for p in found.seen]
        if reminders:
            await conn.execute(
                "UPDATE mail SET state = 'withdrawn', closed_at = ?,"
                " delivered_in_message_id = NULL, delivered_at = NULL"
                f" WHERE id IN ({_marks(reminders)}) AND state = 'delivered' AND kind = 'notice'",
                (now, *reminders),
            )
        if present:
            await conn.execute(
                "UPDATE mail SET state = 'queued', delivered_in_message_id = NULL,"
                " delivered_at = NULL, hold = CASE WHEN kind = 'request' THEN 'returned'"
                f" ELSE NULL END WHERE id IN ({_marks(present)}) AND state = 'delivered'",
                present,
            )
        if orphaned:
            await conn.execute(
                "UPDATE mail SET state = 'withdrawn', reason = 'sender_deleted', closed_at = ?,"
                " delivered_in_message_id = NULL, delivered_at = NULL"
                f" WHERE id IN ({_marks(orphaned)}) AND state = 'delivered'"
                " AND kind IN ('note', 'request')",
                (now, *orphaned),
            )
        if gone:
            await conn.execute(
                "UPDATE mail SET state = 'withdrawn', reason = 'recipient_deleted', closed_at = ?"
                f" WHERE id IN ({_marks(gone)}) AND state = 'delivered'",
                (now, *gone),
            )
        if seen:
            await conn.execute(
                "UPDATE mail SET state = 'read', read_at = ?"
                f" WHERE id IN ({_marks(seen)}) AND state = 'delivered'",
                (now, *seen),
            )
        if began:
            await conn.commit()
    except BaseException:
        if began:
            await conn.rollback()
        raise
    if found.back:
        logger.warning(
            "stranded mail: %d delivered piece(s) with no turn to carry them sent back"
            " (conversation=%s)",
            len(found.back),
            conversation_id or "all",
        )
    if found.seen:
        logger.warning(
            "stranded mail: %d delivered piece(s) in a start row a kill left marked read",
            len(found.seen),
        )
    return len(found.back) + len(found.seen)


# --- automatic delivery --------------------------------------------------------
# What the scheduler (``bungalow.scheduler``) reads and settles. A piece that
# starts an automatic turn is ``queued``, holds nothing, belongs to a chain
# that isn't paused, in a project whose automatic replies aren't stopped: a
# request (its chat answers it); an answer or notice closing a sub-request
# of a request its chat is answering (a re-run for that request, which
# answers it with what has arrived); or an ordinary answer, or the notice
# that a request failed, to the chat that asked (a re-run that carries on).
# Pieces of a paused chain never dispatch and never ride an automatic turn;
# a held piece rides only a person's.

PAUSES = ("budget", "changes", "stopped", "restart", "mode_off", "key")
# The pauses Resume lifts (the rest need Allow).
RESUMABLE = ("stopped", "restart", "mode_off", "key")
ANSWERING, CONTINUING = "answering", "continuing"


def allowed_more(reason: str | None, caps: Mapping[str, int]) -> int | None:
    """What Allow adds to a run of replies paused for ``reason`` (``caps``:
    the limits in force): as many replies as the admin's ``hop_budget`` at
    its budget, as many file changes as one reply may make at its shared
    changes; None for a pause Resume lifts."""
    if reason == "budget":
        return caps["hop_budget"]
    if reason == "changes":
        return caps["max_file_changes"]
    return None
# A notice that starts its chat's re-run even when it closes nothing: an
# automatic answer's failure, which the asker carries on from.
_DISPATCHING_NOTICE = "COALESCE(m.reason, '') LIKE 'failed:%'"
_DISPATCHABLE = (
    "(m.kind IN ('request', 'answer') OR (m.kind = 'notice' AND m.request_id IS NOT NULL"
    " AND COALESCE(m.reason, '') NOT IN ('reminder', 'taken_back')))"
)
# The read request of the same chat that ``m`` closes a sub-request of.
_WAITING_FOR = (
    "FROM mail_waits w JOIN mail r ON r.id = w.request_id WHERE w.sub_id = m.request_id"
    " AND r.recipient_id = m.recipient_id AND m.kind IN ('answer', 'notice')"
    " AND COALESCE(m.reason, '') NOT IN ('reminder', 'taken_back')"
)


def dispatching_notice(piece: Piece) -> bool:
    """A notice that starts its chat's re-run whatever it closes: a failure."""
    return piece.kind == NOTICE and (piece.reason or "").startswith(FAILED_PREFIX)


@dataclass(frozen=True, slots=True)
class Ready:
    """One chat's automatic work, oldest first: the piece that would start
    it (``dispatching``), the request it answers (``target``: the request
    itself for a request turn, the waiting one for a re-run; None for a
    re-run that carries on), and the dispatching piece's chain with its
    counts."""

    chat: str
    project_id: str
    owner_uid: str
    endpoint_id: str
    dispatching: str
    target: str | None
    chain: str
    used: int
    budget: int
    changes: int
    changes_allowed: int
    queued_at: str
    number: int

    @property
    def over_budget(self) -> bool:
        return self.used >= self.budget

    @property
    def changes_left(self) -> int:
        return self.changes_allowed - self.changes


async def ready(conn: aiosqlite.Connection) -> list[Ready]:
    """Every chat's automatic work, one item per chat, the chats in the
    arrival order of their dispatching pieces: its oldest request (a request
    turn); else the oldest piece closing a sub-request of a request it is
    answering (a re-run for that request — none while that request is held
    for the user, or while a turn carrying it runs); else its oldest
    ordinary answer or failure notice (a re-run that carries on)."""
    async with conn.execute(
        "SELECT m.id, m.kind, m.reason, m.recipient_id, m.chain_id, m.project_id, m.owner_uid,"
        " m.queued_at, m.number,"
        f" (SELECT r.id {_WAITING_FOR} AND r.state = 'read' ORDER BY r.number LIMIT 1)"
        " AS closes_for,"
        f" (SELECT r.hold {_WAITING_FOR} AND r.state = 'read' ORDER BY r.number LIMIT 1)"
        " AS closes_hold,"
        f" EXISTS (SELECT 1 {_WAITING_FOR} AND r.state = 'delivered') AS in_flight,"
        " ch.used, ch.budget, ch.changes, ch.changes_allowed, c.endpoint_id"
        " FROM mail m JOIN conversations c ON c.id = m.recipient_id AND c.user_uid = m.owner_uid"
        " JOIN mail_chains ch ON ch.id = m.chain_id JOIN projects p ON p.id = m.project_id"
        f" WHERE m.state = 'queued' AND m.hold IS NULL AND {_DISPATCHABLE}"
        " AND ch.paused IS NULL AND p.auto_paused IS NULL ORDER BY m.queued_at, m.number"
    ) as cursor:
        rows = await cursor.fetchall()
    ranked: dict[str, tuple[int, Any, str | None]] = {}
    for row in rows:
        if row["kind"] == REQUEST:
            rank, target = 0, row["id"]
        elif row["closes_for"] is not None:
            if row["closes_hold"] is not None:
                continue  # given up: its question waits for the user
            rank, target = 1, row["closes_for"]
        elif row["in_flight"]:
            continue  # rides only the turn answering its request, running now
        elif row["kind"] == ANSWER or (row["reason"] or "").startswith(FAILED_PREFIX):
            rank, target = 2, None
        else:
            continue
        found = ranked.get(row["recipient_id"])
        if found is None or rank < found[0]:
            ranked[row["recipient_id"]] = (rank, row, target)
    items = [
        Ready(
            chat=row["recipient_id"],
            project_id=row["project_id"],
            owner_uid=row["owner_uid"],
            endpoint_id=row["endpoint_id"],
            dispatching=row["id"],
            target=target,
            chain=row["chain_id"],
            used=int(row["used"]),
            budget=int(row["budget"]),
            changes=int(row["changes"]),
            changes_allowed=int(row["changes_allowed"]),
            queued_at=row["queued_at"] or "",
            number=int(row["number"]),
        )
        for _, row, target in ranked.values()
    ]
    return sorted(items, key=lambda item: (item.queued_at, item.number))


async def chain_owners(
    conn: aiosqlite.Connection, chain_ids: Iterable[str]
) -> set[tuple[str, str]]:
    """``(owner uid, project id)`` of each of ``chain_ids``."""
    wanted = sorted(set(chain_ids))
    if not wanted:
        return set()
    async with conn.execute(
        f"SELECT owner_uid, project_id FROM mail_chains WHERE id IN ({_marks(wanted)})", wanted
    ) as cursor:
        return {(row[0], row[1]) for row in await cursor.fetchall()}


async def chains_with_work(conn: aiosqlite.Connection, chain_ids: Iterable[str]) -> set[str]:
    """Of ``chain_ids``, the chains automatic work could still carry on with:
    one with a piece ``ready`` would dispatch now or later (``chains_waiting``:
    waiting for its chat, behind another, or for the cap counts), or, not
    paused, with a piece a running turn writes (``pending``) or carries
    (``delivered``). One waiting only on the user, holding only
    notes, or done, does not. An id with no row yet counts (its landing has
    not committed)."""
    wanted = set(chain_ids)
    if not wanted:
        return set()
    ordered = sorted(wanted)
    marks = _marks(ordered)
    known = set(await _ids(conn, f"SELECT id FROM mail_chains WHERE id IN ({marks})", ordered))
    moving = set(
        await _ids(
            conn,
            "SELECT DISTINCT ch.id FROM mail_chains ch JOIN projects p ON p.id = ch.project_id"
            " JOIN mail m ON m.chain_id = ch.id"
            f" WHERE ch.id IN ({marks}) AND ch.paused IS NULL AND p.auto_paused IS NULL"
            " AND m.state IN ('pending', 'delivered')",
            ordered,
        )
    )
    return ((moving | await chains_waiting(conn)) & wanted) | (wanted - known)


async def chains_waiting(conn: aiosqlite.Connection, *, project_id: str | None = None) -> set[str]:
    """The chains, not paused, with a queued piece an automatic turn would
    carry sooner or later, in ``project_id`` or everywhere. ``ready`` names
    one piece per chat, what to start next; a second question waiting for the
    same chat is work all the same. One closing a question that waits for the
    person is not, nor is anything of a paused chain (its own button's) or a
    stopped project."""
    scope, params = ("", []) if project_id is None else (" AND m.project_id = ?", [project_id])
    return set(
        await _ids(
            conn,
            "SELECT DISTINCT ch.id FROM mail m JOIN mail_chains ch ON ch.id = m.chain_id"
            " JOIN projects p ON p.id = m.project_id"
            f" WHERE m.state = 'queued' AND m.hold IS NULL AND {_DISPATCHABLE}"
            " AND ch.paused IS NULL AND p.auto_paused IS NULL AND m.recipient_id IS NOT NULL"
            f" AND NOT EXISTS (SELECT 1 {_WAITING_FOR} AND r.state = 'read'"
            f" AND r.hold IS NOT NULL){scope}",
            params,
        )
    )


async def _paused_chains(conn: aiosqlite.Connection, chain_ids: Iterable[str | None]) -> set[str]:
    wanted = sorted({chain for chain in chain_ids if chain})
    if not wanted:
        return set()
    return set(
        await _ids(
            conn,
            f"SELECT id FROM mail_chains WHERE id IN ({_marks(wanted)}) AND paused IS NOT NULL",
            wanted,
        )
    )


async def _closes_for(conn: aiosqlite.Connection, piece: Piece, state: str) -> Piece | None:
    if piece.request_id is None or piece.kind not in (ANSWER, NOTICE) or piece.reminder:
        return None
    if piece.reason == TAKEN_BACK:
        return None
    found = await _pieces(
        conn,
        f"{_PIECE} r WHERE r.id IN (SELECT w.request_id FROM mail_waits w WHERE w.sub_id = ?)"
        " AND r.recipient_id = ? AND r.state = ? ORDER BY r.number LIMIT 1",
        (piece.request_id, piece.recipient_id, state),
    )
    return found[0] if found else None


def _party(piece: Piece, *, notice_about: bool = False) -> dict[str, Any]:
    """A piece's other chat as the snapshot names it: its sender (for a
    notice, the chat it is about)."""
    return {
        "id": piece.about_id if notice_about else piece.sender_id,
        "number": piece.sender_number,
        "title": piece.sender_title,
    }


@dataclass(frozen=True, slots=True)
class Chain:
    id: str
    first_words: str
    used: int
    budget: int
    changes: int
    changes_allowed: int
    paused: str | None


async def chain(conn: aiosqlite.Connection, chain_id: str) -> Chain | None:
    async with conn.execute(
        "SELECT id, first_words, used, budget, changes, changes_allowed, paused FROM mail_chains"
        " WHERE id = ?",
        (chain_id,),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return None
    return Chain(
        row["id"],
        row["first_words"],
        int(row["used"]),
        int(row["budget"]),
        int(row["changes"]),
        int(row["changes_allowed"]),
        row["paused"],
    )


@dataclass(frozen=True, slots=True)
class AutoPlan:
    """An automatic turn's plan: what it carries and targets (``plan``: the
    target's needs first, which must fit, then what rides as far as it
    fits), the piece that dispatched it, the request it answers
    (``target``), its chain, what it does (``work``: ``answering`` a
    request, or ``continuing`` on answers) and for whom (``for_chat``: the
    asker it answers, or the chat whose answer it reads)."""

    plan: Plan
    dispatching: Piece
    target: Piece | None
    chain: Chain
    work: str
    for_chat: dict[str, Any]


async def auto_plan(
    conn: aiosqlite.Connection, conversation_id: str, dispatching: str, *, owner_uid: str
) -> AutoPlan:
    """The plan of the automatic turn ``dispatching`` starts in its chat, read
    now — ``CarryRefused("unavailable")`` when that piece no longer starts
    one (taken, dismissed, withdrawn, held, its chain paused): nothing is
    claimed, and the scheduler looks again. A request turn carries its one
    request and, riding, the notes and the notices that start nothing — no
    answers, no held piece. A re-run for a request carries what the user's
    Send now would (its arrived answers and notices, and a reminder of it)
    and the rest as it fits. A re-run that carries on carries every ordinary
    answer and failure notice waiting (they fold into one), then the rest.
    Nothing of a paused chain rides."""
    piece = await owned(conn, dispatching, owner_uid)
    if (
        piece is None
        or piece.recipient_id != conversation_id
        or piece.state != QUEUED
        or piece.hold is not None
        or piece.chain_id is None
    ):
        raise CarryRefused("unavailable", dispatching, piece)
    home = await chain(conn, piece.chain_id)
    if home is None or home.paused is not None:
        raise CarryRefused("unavailable", dispatching, piece)
    waiting_here = await waiting(conn, conversation_id)
    paused = await _paused_chains(conn, [p.chain_id for p in waiting_here])

    def rides(p: Piece) -> bool:
        return p.hold is None and (p.chain_id is None or p.chain_id not in paused)

    target: Piece | None = None
    if piece.kind == REQUEST:
        target = piece
        needed: list[Piece] = [piece]
        riding = [
            p
            for p in waiting_here
            if rides(p) and (p.kind == NOTE or (p.kind == NOTICE and not dispatching_notice(p)))
        ]
        work, for_chat = ANSWERING, _party(piece)
    elif (waited := await _closes_for(conn, piece, READ)) is not None:
        if waited.hold is not None:
            raise CarryRefused("unavailable", dispatching, piece)
        target = waited
        planned = await plan(conn, conversation_id, [waited.id], owner_uid=owner_uid)
        closing_paused = await _paused_chains(conn, [p.chain_id for p in planned.pieces])
        needed = [
            p for p in planned.pieces if p.chain_id is None or p.chain_id not in closing_paused
        ]
        if not any(p.id == piece.id for p in needed):
            raise CarryRefused("unavailable", dispatching, piece)
        riding = [p for p in planned.riding if rides(p)]
        work, for_chat = ANSWERING, _party(waited)
    elif await _closes_for(conn, piece, DELIVERED) is not None or not (
        piece.kind == ANSWER or dispatching_notice(piece)
    ):
        raise CarryRefused("unavailable", dispatching, piece)
    else:
        needed = [
            p
            for p in waiting_here
            if rides(p) and (p.kind == ANSWER or dispatching_notice(p))
        ]
        if not any(p.id == piece.id for p in needed):
            raise CarryRefused("unavailable", dispatching, piece)
        taken = {p.id for p in needed}
        riding = [
            p
            for p in waiting_here
            if p.id not in taken and rides(p) and p.kind in (NOTE, NOTICE)
        ]
        work, for_chat = CONTINUING, _party(piece, notice_about=piece.kind == NOTICE)
    return AutoPlan(
        plan=Plan(
            (target,) if target is not None else (),
            tuple(sorted(needed, key=_arrival)),
            tuple(riding),
        ),
        dispatching=piece,
        target=target,
        chain=home,
        work=work,
        for_chat=for_chat,
    )


async def claim_dispatching(
    conn: aiosqlite.Connection,
    conversation_id: str,
    start_row_id: str,
    dispatching: str,
    *,
    now: str | None = None,
) -> bool:
    """An automatic turn's guarded claim of the piece that dispatched it,
    inside its start row's insert transaction (the INSERT holds the write
    lock, so every condition reads what is committed now): still queued
    here, holding nothing, its chain not paused and its project's automatic
    replies not stopped. False — the caller rolls the whole transaction
    back, start row included, silently — when any of it changed since the
    scheduler looked (the mode and the epoch are the caller's to check in
    the same transaction)."""
    return bool(
        await _ids(
            conn,
            "UPDATE mail SET state = 'delivered', hold = NULL, delivered_in_message_id = ?,"
            " delivered_at = ? WHERE id = ? AND recipient_id = ? AND state = 'queued'"
            " AND hold IS NULL AND NOT EXISTS (SELECT 1 FROM mail_chains ch"
            " WHERE ch.id = mail.chain_id AND ch.paused IS NOT NULL)"
            " AND NOT EXISTS (SELECT 1 FROM projects p WHERE p.id = mail.project_id"
            " AND p.auto_paused IS NOT NULL) RETURNING id",
            (start_row_id, now or _now(), dispatching, conversation_id),
        )
    )


async def give_up(
    conn: aiosqlite.Connection,
    conversation_id: str,
    *,
    dispatching: str | None,
    targets: Sequence[str] = (),
    code: str,
    carried: Collection[str] | None = None,
    now: str | None = None,
) -> list[str]:
    """An automatic turn given up on — stopped (``stopped``), or failed on
    its own (the failure's code) — in the caller's transaction, after what
    it carried went back to wait: each request it was answering is held
    ``failed:<code>`` here for the user to answer by hand (queued, or taken
    up earlier and still ``read``) and its asker told at once by a notice,
    which closes it for the asker (and so starts the asker's re-run, as a
    closing piece or a failure it carries on from). The piece that
    dispatched it is held likewise, and a re-run that carried on holds the
    answers and failure notices it took (``carried``: the ids its plan chose),
    so none starts it again — or, given up in its pre-flight (``carried``
    None), every one waiting that it would have taken; one that arrived
    after it started is left to start the next. Returns the notices' ids."""
    hold = f"{FAILED_PREFIX}{code}"
    if not valid_hold(hold):
        raise ValueError(f"no failure {code!r}")
    now = now or _now()
    notices: list[str] = []
    for target in dict.fromkeys(targets):
        held = await _pieces(
            conn,
            "UPDATE mail SET hold = ? WHERE id = ? AND recipient_id = ? AND kind = 'request'"
            " AND state IN ('queued', 'read') AND hold IS NULL RETURNING *",
            (hold, target, conversation_id),
        )
        for request in held:
            notice = await notify(conn, request, hold, now=now)
            if notice is not None:
                notices.append(notice)
    if dispatching is not None:
        await conn.execute(
            "UPDATE mail SET hold = ? WHERE id = ? AND recipient_id = ? AND state = 'queued'"
            " AND hold IS NULL",
            (hold, dispatching, conversation_id),
        )
    if not targets and (carried is None or carried):
        scope, params = "", ()
        if carried is not None:
            scope, params = f" AND m.id IN ({_marks(list(carried))})", tuple(carried)
        await conn.execute(
            f"UPDATE mail SET hold = ? WHERE id IN (SELECT m.id FROM mail m"
            " WHERE m.recipient_id = ? AND m.state = 'queued' AND m.hold IS NULL"
            f" AND (m.kind = 'answer' OR (m.kind = 'notice' AND {_DISPATCHING_NOTICE}))"
            " AND NOT EXISTS (SELECT 1 FROM mail_chains ch WHERE ch.id = m.chain_id"
            f" AND ch.paused IS NOT NULL) AND {_ORDINARY}{scope})",
            (hold, conversation_id, *params),
        )
    logger.info(
        "automatic turn given up conversation=%s code=%s targets=%d notices=%d",
        conversation_id,
        code,
        len(targets),
        len(notices),
    )
    return notices


async def return_dispatching(conn: aiosqlite.Connection, dispatching: str) -> bool:
    """The conversation moved under a dispatched request (an Undo there):
    it goes back to wait for the user (``returned``). An answer or notice
    simply waits to be dispatched again."""
    return bool(
        await _ids(
            conn,
            "UPDATE mail SET hold = 'returned' WHERE id = ? AND kind = 'request'"
            " AND state = 'queued' AND hold IS NULL RETURNING id",
            (dispatching,),
        )
    )


async def charged_chains(
    conn: aiosqlite.Connection, conversation_id: str, turn_id: str
) -> list[str]:
    """The chains an automatic turn is charged to: its own (the dispatching
    piece's, on its start row) and each chain whose request, answer or
    notice it carried — never one it merely touched with a note."""
    return await _ids(
        conn,
        "SELECT chain_id AS id FROM messages WHERE id = ? AND conversation_id = ?"
        " AND chain_id IS NOT NULL UNION SELECT m.chain_id FROM mail m"
        " WHERE m.delivered_in_message_id = ? AND m.recipient_id = ? AND m.chain_id IS NOT NULL"
        f" AND {_DISPATCHABLE}",
        (turn_id, conversation_id, turn_id, conversation_id),
    )


@dataclass(frozen=True, slots=True)
class Cost:
    """What a landed automatic turn took, read from its rows: its model
    requests (steps and answer), its model time (from the start row to its
    last row) and the file changes it made (versions and folders) or
    proposed (one each)."""

    requests: int
    seconds: int
    changes: int


async def turn_cost(
    conn: aiosqlite.Connection, conversation_id: str, turn_id: str, owner_uid: str
) -> Cost:
    async with conn.execute(
        "SELECT role, created_at FROM messages WHERE conversation_id = ?"
        " AND (id = ? OR turn_id = ?)",
        (conversation_id, turn_id, turn_id),
    ) as cursor:
        rows = await cursor.fetchall()
    requests = sum(1 for row in rows if row["role"] == "assistant")
    stamps = sorted(datetime.fromisoformat(row["created_at"]) for row in rows)
    seconds = round((stamps[-1] - stamps[0]).total_seconds()) if len(stamps) > 1 else 0
    # What the turn itself changed or proposed: never a proposal the owner
    # applied after it landed, nor a folder that apply made.
    async with conn.execute(
        "SELECT (SELECT COUNT(*) FROM project_file_versions WHERE owner_uid = :uid"
        " AND turn_id = :turn AND message_id IS NOT NULL AND applied_from_message_id IS NULL)"
        " + (SELECT COUNT(*) FROM project_entries WHERE owner_uid = :uid"
        " AND created_turn_id = :turn AND kind = 'folder' AND created_at <= :last)"
        " + (SELECT COUNT(*) FROM file_proposals p JOIN messages m ON m.id = p.message_id"
        " WHERE p.owner_uid = :uid AND m.turn_id = :turn) AS n",
        {
            "uid": owner_uid,
            "turn": turn_id,
            "last": max((row["created_at"] for row in rows), default=""),
        },
    ) as cursor:
        changes = int((await cursor.fetchone())["n"])
    return Cost(requests, max(0, seconds), changes)


async def charge(
    conn: aiosqlite.Connection, conversation_id: str, turn_id: str, *, owner_uid: str
) -> tuple[list[str], list[str]]:
    """An automatic turn's landing, in its commit: one hop charged to each
    chain it is charged to (``charged_chains``), with its requests, model time
    and file changes; a chain whose shared changes are used up pauses
    (``changes``) before another automatic turn could start with none.
    → ``(chains charged, chains paused)``."""
    chains = await charged_chains(conn, conversation_id, turn_id)
    if not chains:
        return [], []
    cost = await turn_cost(conn, conversation_id, turn_id, owner_uid)
    await conn.execute(
        "UPDATE mail_chains SET used = used + 1, requests = requests + ?, seconds = seconds + ?,"
        f" changes = changes + ? WHERE owner_uid = ? AND id IN ({_marks(chains)})",
        (cost.requests, cost.seconds, cost.changes, owner_uid, *chains),
    )
    paused = await _ids(
        conn,
        "UPDATE mail_chains SET paused = 'changes', banner_hidden_at = NULL"
        f" WHERE id IN ({_marks(chains)}) AND paused IS NULL AND changes >= changes_allowed"
        " RETURNING id",
        chains,
    )
    return chains, paused


async def charge_ended(
    conn: aiosqlite.Connection,
    chain_ids: Iterable[str | None],
    *,
    owner_uid: str,
    requests: int,
    seconds: int,
) -> list[str]:
    """An automatic turn that failed, in the transaction that takes it back:
    one hop charged to each of ``chain_ids`` with its requests and model
    time — never file changes, which go back with it — so its run of replies
    reaches its budget however its answers end (a failure notice starts the
    asker's re-run with no one's say). A person's Stop, and a pre-emption by
    their send, are never charged. → the chains charged."""
    wanted = sorted({chain_id for chain_id in chain_ids if chain_id})
    if not wanted:
        return []
    return await _ids(
        conn,
        "UPDATE mail_chains SET used = used + 1, requests = requests + ?, seconds = seconds + ?"
        f" WHERE owner_uid = ? AND id IN ({_marks(wanted)}) RETURNING id",
        (max(0, requests), max(0, seconds), owner_uid, *wanted),
    )


async def landed(conn: aiosqlite.Connection, turn_id: str) -> bool:
    """Whether the turn started by ``turn_id`` landed (an answer row, or a
    kept end's mark): what charged an automatic turn's run of replies."""
    async with conn.execute(_LANDED.format(marks="?"), (turn_id,)) as cursor:
        return await cursor.fetchone() is not None


async def refund(
    conn: aiosqlite.Connection, conversation_id: str, turn_id: str, *, owner_uid: str
) -> list[str]:
    """An Undo of a landed automatic turn, before its rows go: its hop, time,
    requests and changes taken off the chains it was charged to (never
    below 0). A turn that never landed was never charged, and is never
    refunded (the caller asks ``landed``). A refund never lifts a pause by
    itself."""
    chains = await charged_chains(conn, conversation_id, turn_id)
    if not chains:
        return []
    cost = await turn_cost(conn, conversation_id, turn_id, owner_uid)
    await conn.execute(
        "UPDATE mail_chains SET used = MAX(used - 1, 0), requests = MAX(requests - ?, 0),"
        " seconds = MAX(seconds - ?, 0), changes = MAX(changes - ?, 0)"
        f" WHERE owner_uid = ? AND id IN ({_marks(chains)})",
        (cost.requests, cost.seconds, cost.changes, owner_uid, *chains),
    )
    return chains


async def take_back(
    conn: aiosqlite.Connection,
    conversation_id: str,
    turn_ids: Sequence[str],
    *,
    now: str | None = None,
) -> list[str]:
    """An Undo of an automatic turn whose answers the askers already have
    (delivered or read), in the caller's transaction before its rows go:
    each answered request waits here again — for the user (``returned``)
    when the turn carried it, ``read`` when an earlier turn did — and its
    asker, which keeps the answer, is told it was taken back. Answering it
    again sends a second answer. Returns the requests reopened."""
    if not turn_ids:
        return []
    now = now or _now()
    marks = _marks(turn_ids)
    found = await _pieces(
        conn,
        f"{_PIECE} r WHERE r.kind = 'request' AND r.state = 'answered' AND r.recipient_id = ?"
        " AND r.sender_id IS NOT NULL AND EXISTS (SELECT 1 FROM mail a WHERE a.request_id = r.id"
        f" AND a.kind = 'answer' AND a.sender_id = ? AND a.sender_turn_id IN ({marks})"
        " AND a.state IN ('delivered', 'read')) ORDER BY r.number",
        (conversation_id, conversation_id, *turn_ids),
    )
    reopened: list[str] = []
    for request in found:
        if request.delivered_in_message_id in turn_ids:
            moved = await _ids(
                conn,
                "UPDATE mail SET state = 'queued', hold = 'returned',"
                " delivered_in_message_id = NULL, delivered_at = NULL, read_at = NULL,"
                " closed_at = NULL"
                " WHERE id = ? AND state = 'answered' AND kind = 'request' RETURNING id",
                (request.id,),
            )
        else:
            moved = await _ids(
                conn,
                "UPDATE mail SET state = 'read', read_at = COALESCE(read_at, ?), closed_at = NULL"
                " WHERE id = ? AND state = 'answered' AND kind = 'request' RETURNING id",
                (now, request.id),
            )
        if moved:
            reopened += moved
            await notify(conn, request, TAKEN_BACK, now=now)
    return reopened


async def pause_chains(
    conn: aiosqlite.Connection, chain_ids: Iterable[str | None], reason: str
) -> list[str]:
    """Pause the chains among ``chain_ids`` not paused already, their banner
    shown again. → the ids paused."""
    if reason not in PAUSES:
        raise ValueError(f"no pause {reason!r}")
    wanted = sorted({chain_id for chain_id in chain_ids if chain_id})
    if not wanted:
        return []
    return await _ids(
        conn,
        "UPDATE mail_chains SET paused = ?, banner_hidden_at = NULL"
        f" WHERE id IN ({_marks(wanted)}) AND paused IS NULL RETURNING id",
        (reason, *wanted),
    )


async def pause_waiting(
    conn: aiosqlite.Connection,
    reason: str,
    *,
    project_ids: Iterable[str] | None = None,
    delivered: bool = False,
) -> list[tuple[str, str]]:
    """Pause every chain with automatic work waiting (a queued piece that
    could start a turn), in ``project_ids`` or everywhere — at startup
    (``restart``: nothing resumes on its own) and when Project Mode goes off
    (``mode_off``). ``delivered`` (startup) counts a piece still delivered
    too: a turn the startup sweep couldn't take back carries it, and the
    first later sweep puts it back to wait. → ``(owner uid, project id)`` of
    each chain paused."""
    if reason not in PAUSES:
        raise ValueError(f"no pause {reason!r}")
    params: list[Any] = [reason]
    scope = ""
    if project_ids is not None:
        ids = sorted(set(project_ids))
        if not ids:
            return []
        scope = f" AND m.project_id IN ({_marks(ids)})"
        params += ids
    waiting = "(m.state = 'queued' AND m.hold IS NULL)"
    if delivered:
        waiting = f"({waiting} OR m.state = 'delivered')"
    async with conn.execute(
        "UPDATE mail_chains SET paused = ?, banner_hidden_at = NULL WHERE paused IS NULL"
        f" AND id IN (SELECT m.chain_id FROM mail m WHERE {waiting}"
        f" AND m.chain_id IS NOT NULL AND {_DISPATCHABLE}{scope})"
        " RETURNING owner_uid, project_id",
        params,
    ) as cursor:
        return [(row["owner_uid"], row["project_id"]) for row in await cursor.fetchall()]


async def has_orphaned(conn: aiosqlite.Connection, *, sender_id: str) -> bool:
    """Whether ``withdraw_orphaned`` would find anything of ``sender_id``'s
    (the same condition): a read, so a pre-flight takes the write lock only
    when it would."""
    async with conn.execute(
        "SELECT 1 FROM mail WHERE state = 'pending' AND kind IN ('note', 'request')"
        " AND NOT EXISTS (SELECT 1 FROM messages x WHERE x.id = mail.sender_turn_id)"
        " AND sender_id = ? LIMIT 1",
        (sender_id,),
    ) as cursor:
        return await cursor.fetchone() is not None


async def withdraw_orphaned(
    conn: aiosqlite.Connection, *, sender_id: str | None = None, now: str | None = None
) -> list[str]:
    """The belt for ``pending`` mail whose sending turn's start row is gone (a
    turn no sweep could take back): it can never land, so it is withdrawn.
    At startup for every chat; with ``sender_id``, for that chat only, from
    its pre-flight sweep when nothing is live there."""
    scope = " AND sender_id = ?" if sender_id is not None else ""
    return await _ids(
        conn,
        "UPDATE mail SET state = 'withdrawn', reason = 'restart', closed_at = ?"
        " WHERE state = 'pending' AND kind IN ('note', 'request')"
        f" AND NOT EXISTS (SELECT 1 FROM messages x WHERE x.id = mail.sender_turn_id){scope}"
        " RETURNING id",
        (now or _now(), *((sender_id,) if sender_id is not None else ())),
    )


# --- the user's view -----------------------------------------------------------


async def dismiss(
    conn: aiosqlite.Connection, mail_id: str, owner_uid: str, *, now: str | None = None
) -> tuple[bool, Piece | None]:
    """The user's Don't send (a note, answer or notice waiting for its
    chat's next turn) or Dismiss (a request waiting to be answered, any
    hold): one guarded UPDATE whose row count is the answer, and for a
    request a notice to its asker (``notify``) in the same transaction (the
    caller commits). A dismissed request stays, marked; a dismissed closing
    piece counts as seen. ``(True, piece)`` when done; ``(False, piece)``
    when it no longer waits; ``(False, None)`` when ``owner_uid`` has no
    such piece."""
    now = now or _now()
    async with conn.execute(
        "UPDATE mail SET state = 'dismissed', closed_at = ?"
        " WHERE id = ? AND owner_uid = ? AND state = 'queued'"
        " AND kind IN ('note', 'request', 'answer', 'notice') RETURNING *",
        (now, mail_id, owner_uid),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return False, await owned(conn, mail_id, owner_uid)
    (piece,) = await _about(conn, [Piece.from_row(row)])
    if piece.kind == REQUEST:
        await notify(conn, piece, DISMISSED_NOTICE, now=now)
    return True, piece


async def owned(conn: aiosqlite.Connection, mail_id: str, owner_uid: str) -> Piece | None:
    """``owner_uid``'s piece ``mail_id``, or None."""
    pieces = await _pieces(conn, f"{_PIECE} WHERE id = ? AND owner_uid = ?", (mail_id, owner_uid))
    return pieces[0] if pieces else None


async def recent(
    conn: aiosqlite.Connection, project_id: str, owner_uid: str, *, limit: int = RECENT_LIMIT
) -> list[Piece]:
    """The project's notes that were sent (their sending turn landed),
    newest first, at most ``limit``."""
    return await _pieces(
        conn,
        f"{_PIECE} WHERE project_id = ? AND owner_uid = ? AND kind = 'note'"
        " AND queued_at IS NOT NULL ORDER BY queued_at DESC, number DESC LIMIT ?",
        (project_id, owner_uid, limit),
    )


async def sent_from(
    conn: aiosqlite.Connection, conversation_id: str
) -> dict[tuple[str, str], Piece]:
    """What the chat's calls sent, by ``(step row id, call id)`` — the fold
    chips' states."""
    return {
        (p.sender_message_id or "", p.call_id or ""): p
        for p in await _pieces(
            conn, f"{_PIECE} WHERE sender_id = ? AND call_id IS NOT NULL", (conversation_id,)
        )
    }


@dataclass(frozen=True, slots=True)
class TurnMail:
    """A turn's mail, for Undo's question: what it sent (its answers
    included), what it carried that is still delivered or read, the
    requests it answered, the answers and notices waiting in this chat
    about requests it sent (taking the turn back withdraws them), and, by
    carried piece, the request this chat is answering that it goes back to
    wait for (``closing_for``: a closing piece whose request still waits
    here once the turn is taken back — it rides only a turn for that
    request, never the next message)."""

    sent: list[Piece]
    carried: list[Piece]
    answered: list[Piece] = field(default_factory=list)
    replies: list[Piece] = field(default_factory=list)
    closing_for: dict[str, Piece] = field(default_factory=dict)


async def turn_mail(conn: aiosqlite.Connection, conversation_id: str, turn_id: str) -> TurnMail:
    sent = await _pieces(
        conn,
        f"{_PIECE} WHERE sender_id = ? AND sender_turn_id = ? ORDER BY number",
        (conversation_id, turn_id),
    )
    carried = await _pieces(
        conn,
        f"{_PIECE} WHERE delivered_in_message_id = ? AND recipient_id = ?"
        f" AND state IN ('delivered', 'read'){_ARRIVAL}",
        (turn_id, conversation_id),
    )
    answered = await _pieces(
        conn,
        f"{_PIECE} r WHERE r.kind = 'request' AND EXISTS (SELECT 1 FROM mail a"
        " WHERE a.request_id = r.id AND a.kind = 'answer' AND a.sender_id = ?"
        " AND a.sender_turn_id = ?) ORDER BY r.number",
        (conversation_id, turn_id),
    )
    asked = [piece.id for piece in sent if piece.kind == REQUEST]
    replies = (
        await _pieces(
            conn,
            f"{_PIECE} WHERE recipient_id = ? AND state = 'queued'"
            f" AND kind IN ('answer', 'notice') AND request_id IN ({_marks(asked)}){_ARRIVAL}",
            (conversation_id, *asked),
        )
        if asked
        else []
    )
    # Its request still taken up here once the turn goes: read now, or
    # answered by this turn with the answer still queued (withdrawn with it).
    # One this turn carried itself waits for the user instead.
    async with conn.execute(
        "SELECT m.id AS piece_id, r.* FROM mail m JOIN mail_waits w ON w.sub_id = m.request_id"
        " JOIN mail r ON r.id = w.request_id WHERE m.delivered_in_message_id = :turn"
        " AND m.recipient_id = :chat AND m.state IN ('delivered', 'read')"
        " AND m.kind IN ('answer', 'notice')"
        " AND COALESCE(m.reason, '') NOT IN ('reminder', 'taken_back')"
        " AND r.recipient_id = :chat AND r.kind = 'request' AND r.sender_id IS NOT NULL"
        " AND COALESCE(r.delivered_in_message_id, '') <> :turn"
        " AND (r.state IN ('delivered', 'read') OR (r.state = 'answered' AND EXISTS"
        " (SELECT 1 FROM mail a WHERE a.request_id = r.id AND a.kind = 'answer'"
        " AND a.sender_id = :chat AND a.sender_turn_id = :turn AND a.state = 'queued')))"
        " ORDER BY r.number",
        {"turn": turn_id, "chat": conversation_id},
    ) as cursor:
        closing_for: dict[str, Piece] = {}
        for row in await cursor.fetchall():
            closing_for.setdefault(row["piece_id"], Piece.from_row(row))
    return TurnMail(sent, carried, answered, replies, closing_for)


async def answers_by_turn(
    conn: aiosqlite.Connection, conversation_id: str
) -> dict[str, list[Piece]]:
    """The answers the chat's turns gave, by turn: each sent to its asker
    as the answer to a request that turn targeted (the line under an
    answering reply)."""
    grouped: dict[str, list[Piece]] = {}
    for piece in await _pieces(
        conn,
        f"{_PIECE} WHERE sender_id = ? AND kind = 'answer' ORDER BY number",
        (conversation_id,),
    ):
        grouped.setdefault(piece.sender_turn_id or "", []).append(piece)
    return grouped


async def left_waiting_by_turn(
    conn: aiosqlite.Connection, conversation_id: str
) -> dict[str, list[Piece]]:
    """The requests this chat is answering that wait on sub-requests, by
    each turn that sent one of those sub-requests (a reply that left its
    question waiting on the answers it asked for)."""
    async with conn.execute(
        "SELECT DISTINCT s.sender_turn_id AS turn_id, r.* FROM mail r"
        " JOIN mail_waits w ON w.request_id = r.id JOIN mail s ON s.id = w.sub_id"
        " WHERE r.recipient_id = ? AND r.kind = 'request' AND r.state = 'read'"
        " AND s.sender_id = ? ORDER BY r.number",
        (conversation_id, conversation_id),
    ) as cursor:
        rows = await cursor.fetchall()
    grouped: dict[str, list[Piece]] = {}
    for row in rows:
        grouped.setdefault(row["turn_id"] or "", []).append(Piece.from_row(row))
    return grouped


# --- where things wait ---------------------------------------------------------


async def requests_waiting(
    conn: aiosqlite.Connection, conversation_id: str, *, dismissed_since: str | None = None
) -> list[Piece]:
    """The requests waiting for this chat's user to Answer or Dismiss
    (``queued``, any hold), in arrival order — with those dismissed at or
    after ``dismissed_since`` when given, so a dismissed one stays in view
    (marked by its state) until then."""
    if dismissed_since is None:
        return await _pieces(
            conn,
            f"{_PIECE} WHERE recipient_id = ? AND state = 'queued' AND kind = 'request'{_ARRIVAL}",
            (conversation_id,),
        )
    return await _pieces(
        conn,
        f"{_PIECE} WHERE recipient_id = ? AND kind = 'request' AND (state = 'queued'"
        f" OR (state = 'dismissed' AND closed_at >= ?)){_ARRIVAL}",
        (conversation_id, dismissed_since),
    )


async def open_subs(
    conn: aiosqlite.Connection, request_ids: Sequence[str]
) -> dict[str, list[Piece]]:
    """The sub-requests of each of ``request_ids`` still open for the
    answering rule (``_OPEN_SUB``), by request; absent when none."""
    if not request_ids:
        return {}
    async with conn.execute(
        "SELECT w.request_id AS waiting_id, s.* FROM mail_waits w JOIN mail s ON s.id = w.sub_id"
        f" WHERE w.request_id IN ({_marks(request_ids)}) AND {_OPEN_SUB} ORDER BY s.number",
        tuple(request_ids),
    ) as cursor:
        rows = await cursor.fetchall()
    grouped: dict[str, list[Piece]] = {}
    for row in rows:
        grouped.setdefault(row["waiting_id"], []).append(Piece.from_row(row))
    return grouped


@dataclass(frozen=True, slots=True)
class Answering:
    """A request a chat took up and has not answered (``read``): the
    answers and notices about its sub-requests that have arrived
    (``closing``, queued: carrying them with it answers it, once ``open``
    is empty) and the sub-requests still open."""

    request: Piece
    closing: list[Piece]
    open: list[Piece]

    @property
    def answers_now(self) -> bool:
        """Whether a turn carrying it would answer it (nothing left open)."""
        return not self.open


async def _answering(conn: aiosqlite.Connection, requests: list[Piece]) -> list[Answering]:
    subs = await open_subs(conn, [piece.id for piece in requests])
    out = []
    for request in requests:
        arrived = await closing(conn, request.recipient_id or "", [request.id])
        out.append(Answering(request, arrived, subs.get(request.id, [])))
    return out


async def answering(conn: aiosqlite.Connection, conversation_id: str) -> list[Answering]:
    """Every request this chat took up and has not answered yet, oldest
    first — the "answers have arrived" line for those with ``closing``."""
    return await _answering(
        conn,
        await _pieces(
            conn,
            f"{_PIECE} WHERE recipient_id = ? AND state = 'read' AND kind = 'request'"
            " ORDER BY number",
            (conversation_id,),
        ),
    )


@dataclass(frozen=True, slots=True)
class ProjectWaiting:
    """Where the next click is in a project: the ``questions`` waiting to
    be answered (queued requests, any hold), the ``answers`` (and notices)
    waiting for their chat's next message, and the requests chats are
    ``answering`` that wait on other chats."""

    questions: list[Piece]
    answers: list[Piece]
    answering: list[Answering]


async def project_waiting(
    conn: aiosqlite.Connection, project_id: str, owner_uid: str
) -> ProjectWaiting:
    """What waits where in ``owner_uid``'s project, each list in arrival
    order (``answering`` oldest first)."""
    scope = "project_id = ? AND owner_uid = ? AND recipient_id IS NOT NULL"
    questions = await _pieces(
        conn,
        f"{_PIECE} WHERE {scope} AND state = 'queued' AND kind = 'request'{_ARRIVAL}",
        (project_id, owner_uid),
    )
    answers = await _pieces(
        conn,
        f"{_PIECE} WHERE {scope} AND state = 'queued' AND kind IN ('answer', 'notice')"
        f" AND COALESCE(reason, '') <> 'reminder'{_ARRIVAL}",
        (project_id, owner_uid),
    )
    taken_up = await _pieces(
        conn,
        f"{_PIECE} WHERE {scope} AND state = 'read' AND kind = 'request' ORDER BY number",
        (project_id, owner_uid),
    )
    return ProjectWaiting(questions, answers, await _answering(conn, taken_up))


async def waiting_counts(
    conn: aiosqlite.Connection, project_id: str, owner_uid: str
) -> dict[str, dict[str, int]]:
    """For each chat of the project with something waiting:
    ``{requests, answers}`` — the questions waiting to be answered there;
    and the answers and notices waiting for its next message, plus each
    question it took up that waits on nothing now (its arrived answers
    counted once, with it — as the project page counts them)."""
    scope = "m.project_id = :project AND m.owner_uid = :uid AND m.recipient_id IS NOT NULL"
    async with conn.execute(
        "SELECT recipient_id, SUM(kind = 'request') AS requests, SUM(kind <> 'request') AS answers"
        f" FROM (SELECT m.recipient_id, m.kind FROM mail m WHERE {scope} AND m.state = 'queued'"
        " AND (m.kind = 'request' OR (m.kind IN ('answer', 'notice')"
        f" AND {_ORDINARY}))"
        f" UNION ALL SELECT m.recipient_id, 'answer' FROM mail m WHERE {scope}"
        " AND m.state = 'read' AND m.kind = 'request' AND NOT EXISTS (SELECT 1 FROM mail_waits w"
        f" JOIN mail s ON s.id = w.sub_id WHERE w.request_id = m.id AND {_OPEN_SUB}))"
        " GROUP BY recipient_id",
        {"project": project_id, "uid": owner_uid},
    ) as cursor:
        rows = await cursor.fetchall()
    return {
        row["recipient_id"]: {"requests": int(row["requests"]), "answers": int(row["answers"])}
        for row in rows
    }


@dataclass(frozen=True, slots=True)
class DeleteSummary:
    """What deleting a chat does to its mail, for the confirm: ``unsent`` —
    notes and requests it sent that won't arrive; ``asked`` — its requests
    other chats are answering, withdrawn; ``questions`` — requests waiting
    for it or being answered by it, whose askers are told it was deleted;
    ``waiting`` — the notes, answers and notices waiting for it, never
    read."""

    unsent: list[Piece]
    asked: list[Piece]
    questions: list[Piece]
    waiting: list[Piece]

    def __bool__(self) -> bool:
        return bool(self.unsent or self.asked or self.questions or self.waiting)


async def delete_summary(
    conn: aiosqlite.Connection, owner_uid: str, conversation_id: str
) -> DeleteSummary:
    """``withdraw_deleted_chats``'s effect on the chat, read ahead."""
    mine = (owner_uid, conversation_id)
    unsent = await _pieces(
        conn,
        f"{_PIECE} WHERE owner_uid = ? AND sender_id = ? AND state IN ('pending', 'queued')"
        " AND kind IN ('note', 'request') ORDER BY number",
        mine,
    )
    asked = await _pieces(
        conn,
        f"{_PIECE} WHERE owner_uid = ? AND sender_id = ? AND state IN ('delivered', 'read')"
        " AND kind = 'request' ORDER BY number",
        mine,
    )
    questions = await _pieces(
        conn,
        f"{_PIECE} WHERE owner_uid = ? AND recipient_id = ? AND kind = 'request'"
        " AND state IN ('pending', 'queued', 'delivered', 'read') ORDER BY number",
        mine,
    )
    waiting_here = await _pieces(
        conn,
        f"{_PIECE} WHERE owner_uid = ? AND recipient_id = ? AND kind <> 'request'"
        " AND state IN ('pending', 'queued') AND COALESCE(reason, '') <> 'reminder'"
        " ORDER BY number",
        mine,
    )
    return DeleteSummary(unsent, asked, questions, waiting_here)
