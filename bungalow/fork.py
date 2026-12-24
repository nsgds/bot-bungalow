"""Forking a chat (M18): a new chat holding a copy of another's whole turns
up to a point, on any model. Copy, never a tree: the source is untouched,
the fork's rows are its own (new ids, the turn id still its start row's),
and nothing here reaches back into the source but the plain ``copied_from``
link, which only display and replay lookups read.

The pieces another chat's mail put in the copied turns are frozen onto the
copies (``mail.copy_carried``), so the fork renders them and keeps the rule
that its writes are proposals. Mail the source sent stays the source's.
Every column of every copied table has a decision (``COLUMN_DECISIONS``);
a test fails on a column without one.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiosqlite

from bungalow import attachments, codec, mail
from bungalow.turns import starts_turn

# How each column of a copied row is written. new: a fresh id; fork: the
# fork's id; remap: the copied row's id for a source id; copy: as stored;
# clear: NULL; same_model: as stored on the same (endpoint, model), else
# NULL; set: written by the fork route itself.
COLUMN_DECISIONS: dict[str, dict[str, str]] = {
    "conversations": {
        "id": "new",
        "user_uid": "copy",
        "endpoint_id": "set",
        "model": "set",
        "title": "set",
        "created_at": "set",
        "updated_at": "set",
        "draft": "set",
        "composer_prefs": "copy",
        "system_prompt": "copy",
        "system_prompt_name": "copy",
        "summary": "set",
        "summary_upto_message_id": "set",
        "summary_created_at": "set",
        "title_origin": "set",
        "project_id": "copy",
        "project_number": "set",
        "seen_at": "clear",
        "forked_from": "set",
        "forked_from_number": "set",
        "forked_from_title": "set",
        "forked_at": "set",
        "fork_note_sent": "set",
        "fork_note_received": "set",
    },
    "messages": {
        "id": "new",
        "conversation_id": "fork",
        "role": "copy",
        "content": "copy",
        "created_at": "copy",
        "reasoning": "copy",
        "reasoning_enabled": "copy",
        "streamed": "copy",
        "long_response": "copy",
        "reasoning_level": "copy",
        "prompt_tokens": "same_model",
        "raw_write_excess": "same_model",
        "turn_id": "remap",
        "tool_calls": "copy",
        "tool_call_id": "copy",
        "tool_name": "copy",
        "tool_status": "copy",
        "tool_summary": "copy",
        "tools_hash": "same_model",
        "tools_est": "same_model",
        "turn_end": "copy",
        "chain_id": "clear",
        "origin": "copy",
        "finish_reason": "copy",
        "copied_from": "set",
        "copied_model": "set",
    },
    "attachments": {
        "id": "new",
        "message_id": "remap",
        "user_uid": "copy",
        "kind": "copy",
        "filename": "copy",
        "mime": "copy",
        "size": "copy",
        "stored_path": "set",
        "token_estimate": "copy",
        "created_at": "copy",
        "source_id": "remap",
        "page": "copy",
        "version_id": "copy",
        "copy_dim": "copy",
        "origin": "copy",
        "sealed_for": "copy",
    },
    "file_proposals": {
        "message_id": "remap",
        "owner_uid": "copy",
        "path": "copy",
        "reason": "copy",
        "file_id": "copy",
        "applied_version_id": "copy",
        "applied_number": "copy",
        "applied_at": "copy",
    },
}

# The fork route's own values that an encrypted project stores sealed.
SEALED_SET = frozenset({"title", "draft", "summary", "forked_from_title"})

# Tables that reference a chat, a message or a turn and are NOT copied, and
# why (the test's second half: a new referencing table needs a line here or
# above).
NOT_COPIED: dict[str, str] = {
    "mail": "live lifecycle; the fork gets frozen copies (mail.copy_carried)",
    "mail_chains": "live lifecycle (started_in names the source's turn)",
    "project_file_versions": "file history is the project's; read through copied_from",
    "project_entries": "Undo provenance; a copied turn is never undone",
}

LEFT_OUT_LINE = (
    "[The earlier part of this conversation, {count} {noun} copied from {source}, is left out:"
    " it does not fit this model's window. Its messages are still shown to the user.]"
)


class ForkRefused(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message


@dataclass
class Point:
    """What a fork at a message copies: the source rows of the whole turns
    before or through it, in order, each turn's rows as a group; and the
    draft (the text of the user message forked at, else empty)."""

    turns: list[list[Any]]
    draft: str = ""
    draft_attachments: int = 0

    @property
    def rows(self) -> list[Any]:
        return [row for turn in self.turns for row in turn]


@dataclass
class Copied:
    fork_id: str
    row_map: dict[str, str]
    links: list[tuple[str, str]] = field(default_factory=list)
    attachments: int = 0
    mail: int = 0


def group_turns(rows: Sequence[Any]) -> list[list[Any]]:
    """``rows`` (conversation order) in turns: each starts at a row that
    starts one (``starts_turn``); rows before any (legacy) form the first."""
    turns: list[list[Any]] = []
    for row in rows:
        if starts_turn(row) or not turns:
            turns.append([row])
        else:
            turns[-1].append(row)
    return turns


def finished(turn: Sequence[Any]) -> bool:
    """A turn that ended: it has an answer (an assistant row without calls),
    or its last row says how it was kept (``turn_end``)."""
    if turn and turn[-1]["turn_end"] is not None:
        return True
    return any(row["role"] == "assistant" and not row["tool_calls"] for row in turn)


async def source_rows(conn: aiosqlite.Connection, conversation_id: str) -> list[Any]:
    async with conn.execute(
        "SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at, rowid",
        (conversation_id,),
    ) as cursor:
        return list(await cursor.fetchall())


def resolve(rows: Sequence[Any], at_message_id: str) -> Point:
    turns = group_turns(rows)
    for index, turn in enumerate(turns):
        for row in turn:
            if row["id"] != at_message_id:
                continue
            if row is turn[0] and row["role"] == "user" and starts_turn(row):
                if row["origin"] == "auto":
                    raise ForkRefused(422, "bad_point", "Fork from a reply in this turn instead")
                copied = turns[:index]
                draft = str(row["content"] or "")
            else:
                copied = turns[: index + 1]
                draft = ""
            if not all(finished(t) for t in copied):
                raise ForkRefused(409, "unfinished", "That reply isn't finished yet")
            return Point(copied, draft)
    raise ForkRefused(404, "message_not_found", "message not found")


async def plan_links(
    conn: aiosqlite.Connection, uid: str, row_ids: Sequence[str]
) -> list[tuple[Any, str, str | None]]:
    """The attachment rows on ``row_ids``, each with its copy's id and, for
    one with stored bytes, the copy's own stored path — decided before the
    write lock so the links can be made outside it."""
    if not row_ids:
        return []
    marks = ",".join("?" * len(row_ids))
    async with conn.execute(
        f"SELECT * FROM attachments WHERE message_id IN ({marks}) ORDER BY created_at, rowid",
        tuple(row_ids),
    ) as cursor:
        rows = await cursor.fetchall()
    planned: list[tuple[Any, str, str | None]] = []
    for row in rows:
        new_id = uuid4().hex
        path = None
        if row["stored_path"]:
            extension = Path(row["stored_path"]).suffix.lstrip(".") or "bin"
            path = attachments.new_stored_path(uid, new_id, extension)
        planned.append((row, new_id, path))
    return planned


def make_links(data_dir: Path, planned: Sequence[tuple[Any, str, str | None]]) -> list[str]:
    """Each planned stored copy linked (``attachments.link_file``); on any
    failure the ones made are removed and the error raised."""
    made: list[str] = []
    try:
        for row, _, path in planned:
            if path:
                attachments.link_file(data_dir, row["stored_path"], path)
                made.append(path)
    except BaseException:
        attachments.delete_files(data_dir, made)
        raise
    return made


def _values(table: str, row: Mapping[str, Any], given: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for column, decision in COLUMN_DECISIONS[table].items():
        if column in given:
            out[column] = given[column]
        elif decision == "copy":
            out[column] = codec.raw(row, column)
        elif decision == "clear":
            out[column] = None
        else:
            raise KeyError(f"{table}.{column} ({decision}) needs a value")
    return out


async def _insert(conn: aiosqlite.Connection, table: str, values: Mapping[str, Any]) -> None:
    columns = list(values)
    await conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
        tuple(values[c] for c in columns),
    )


async def copy(
    conn: aiosqlite.Connection,
    source: Mapping[str, Any],
    point: Point,
    planned: Sequence[tuple[Any, str, str | None]],
    conversation: Mapping[str, Any],
    *,
    same_model: bool,
) -> Copied:
    """Insert the fork (``conversation``: the ``set`` columns) and its copies
    of ``point``'s rows, their attachments (``planned``), proposals and the
    pieces they carried. Inside the caller's write transaction."""
    fork_id = conversation["id"]
    rows = point.rows
    row_map = {row["id"]: uuid4().hex for row in rows}
    project_id = source["project_id"]
    sealed = {
        column: codec.seal(project_id, value) if column in SEALED_SET else value
        for column, value in conversation.items()
    }
    await _insert(conn, "conversations", _values("conversations", source, sealed))
    for row in rows:
        given: dict[str, Any] = {
            "id": row_map[row["id"]],
            "conversation_id": fork_id,
            "turn_id": row_map.get(row["turn_id"]) if row["turn_id"] is not None else None,
            "copied_from": row["copied_from"] or row["id"],
            "copied_model": (
                (row["copied_model"] or source["model"]) if row["role"] != "user" else None
            ),
        }
        for column in ("prompt_tokens", "raw_write_excess", "tools_hash", "tools_est"):
            given[column] = row[column] if same_model else None
        await _insert(conn, "messages", _values("messages", row, given))
    attachment_map = {row["id"]: new_id for row, new_id, _ in planned}
    for row, new_id, path in planned:
        source_id = row["source_id"]
        await _insert(
            conn,
            "attachments",
            _values(
                "attachments",
                row,
                {
                    "id": new_id,
                    "message_id": row_map[row["message_id"]],
                    "stored_path": path,
                    "source_id": attachment_map.get(source_id) if source_id else None,
                },
            ),
        )
    if rows:
        marks = ",".join("?" * len(rows))
        async with conn.execute(
            f"SELECT * FROM file_proposals WHERE message_id IN ({marks})",
            tuple(row["id"] for row in rows),
        ) as cursor:
            proposals = await cursor.fetchall()
        for proposal in proposals:
            given = {"message_id": row_map[proposal["message_id"]]}
            await _insert(conn, "file_proposals", _values("file_proposals", proposal, given))
    carried = await mail.copy_carried(conn, source["id"], row_map)
    return Copied(
        fork_id,
        row_map,
        attachments=len(planned),
        mail=carried,
    )


def left_out_summary(
    source_summary: str | None, count: int, source_number: int | None, source_title: str
) -> str:
    """The summary of a fork that leaves out its oldest part: the source's
    own summary when one applied, then the line saying what is left out."""
    title = mail.neutralize_markers(source_title)
    named = f"chat #{source_number} “{title}”" if source_number else f"“{title}”"
    line = LEFT_OUT_LINE.format(
        count=count, noun="exchange" if count == 1 else "exchanges", source=named
    )
    return f"{source_summary}\n\n{line}" if source_summary else line


def note(conversation: Mapping[str, Any]) -> str | None:
    """The sentence a fork's model is told once, after its prompt: that
    requests sent or received before the copy belong to the source.
    Rendered from what was decided at the fork, never recomputed."""
    try:
        sent = bool(conversation["fork_note_sent"])
        received = bool(conversation["fork_note_received"])
    except (KeyError, IndexError):
        return None
    if not (sent or received):
        return None
    title = mail.neutralize_markers(str(conversation["forked_from_title"] or ""))
    number = conversation["forked_from_number"]
    parts = [f"This conversation was copied from chat #{number} “{title}”."]
    if sent:
        parts.append("Answers to requests it sent before the copy go to that chat, not here.")
    if received:
        parts.append(
            "Requests it received before the copy can only be answered there; a reply here is"
            " not sent to anyone."
        )
    return " ".join(parts)


def system_prompt(conversation: Mapping[str, Any]) -> str | None:
    """The chat's own prompt with a fork's note after it: what every request
    puts first in its system message."""
    prompt = conversation["system_prompt"]
    extra = note(conversation)
    if extra is None:
        return prompt
    return f"{prompt}\n\n{extra}" if prompt else extra
