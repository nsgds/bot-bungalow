"""The write tools on their own (``tools.run_call`` with a ``StepWrites``,
no loop): the definitions exactly as sent, which chats are offered them,
the dispatch and its refusals, the arguments, and each runner's results —
a new file, a rewrite, an edit matched on the text as read_file shows it
(CRLF, UTF-16/32 of either byte order, BOMs kept, bytes outside the span
identical), an append with its line break, the miss kinds, text files only,
the size bounds, the change budget, the disk floor, the write deadline,
chaining within a step, and a runner that writes no row. The early ends'
wording and the replay's stand-in are here too, as pure functions."""

import codecs
import dataclasses
import json
import threading
import tracemalloc
from collections.abc import AsyncIterator
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import png_bytes
from fastapi import FastAPI
from pdf_fixtures import simple_pdf
from test_files_upload import new_project, query
from test_tools_files import call, folder, upload

from bungalow import filestore, toolloop, tools, upstream
from bungalow.db import connect, db_path

MIB = filestore.MIB


@pytest.fixture
async def conn(app: FastAPI) -> AsyncIterator[aiosqlite.Connection]:
    connection = await connect(db_path(app.state.settings.data_dir))
    try:
        yield connection
    finally:
        await connection.close()


def ctx(
    app: FastAPI,
    conn: aiosqlite.Connection,
    project_id: str,
    *,
    writes: bool = True,
    live: set[str] | None = None,
    **kwargs: Any,
) -> tools.ToolContext:
    return tools.ToolContext(
        conn,
        app.state.settings.data_dir,
        project_id,
        "alice",
        False,
        writes=writes,
        quota=1 << 40,
        live=live if live is not None else set(),
        **kwargs,
    )


async def write(
    app: FastAPI,
    conn: aiosqlite.Connection,
    project_id: str,
    name: str,
    arguments: dict[str, Any],
    *,
    step: tools.StepWrites | None = None,
    **kwargs: Any,
) -> tools.ToolResult:
    return await tools.run_call(
        ctx(app, conn, project_id, **kwargs), call(name, arguments), writes=step
    )


async def rows_of(app: FastAPI) -> tuple[int, int]:
    """(versions, entries) in the database."""
    versions = (await query(app, "SELECT COUNT(*) FROM project_file_versions"))[0][0]
    entries = (await query(app, "SELECT COUNT(*) FROM project_entries"))[0][0]
    return versions, entries


# --- the definitions -------------------------------------------------------------------


WRITE_DEFINITIONS = [
    {
        "function": {
            "description": (
                "Create a text file in this project, or replace all of a text file's content."
                " Folders missing from the path are created. The earlier content stays in the"
                " file's history, so nothing is lost. To change part of a file use edit_file,"
                " and to add to its end use append_file. A call longer than your reply can hold"
                " is cut off and discards your whole reply and its file changes, so write a long"
                " file in parts of a few hundred lines: write_file with the first part, then"
                " append_file for each next part. A web page or SVG is previewed with no scripts"
                " and nothing fetched, so put its CSS in a style element and use no script, link"
                " or external images. Text files only, up to 1 MB. Returns the version written."
            ),
            "name": "write_file",
            "parameters": {
                "additionalProperties": False,
                "properties": {
                    "content": {
                        "description": "The file's complete new content, exactly as it should"
                        " be saved.",
                        "type": "string",
                    },
                    "path": {
                        "description": "The file's path in the project, like notes/plan.md.",
                        "type": "string",
                    },
                },
                "required": ["content", "path"],
                "type": "object",
            },
        },
        "type": "function",
    },
    {
        "function": {
            "description": (
                "Replace text in a text file in this project. old_text must match the file's"
                " current content exactly, including spaces, indentation and line breaks, and"
                " must occur exactly once unless replace_all is true. Copy old_text from what"
                " read_file returned, without the header line. If it is not found, the file may"
                " have changed: read it again. Each edit saves a new version, and the earlier"
                " one stays in the file's history. Text files up to 1 MB."
            ),
            "name": "edit_file",
            "parameters": {
                "additionalProperties": False,
                "properties": {
                    "new_text": {
                        "description": "The text to put in its place. Empty to delete old_text.",
                        "type": "string",
                    },
                    "old_text": {
                        "description": "The exact text to replace, copied from the file.",
                        "type": "string",
                    },
                    "path": {
                        "description": "The file's path in the project, like notes/plan.md.",
                        "type": "string",
                    },
                    "replace_all": {
                        "description": "true to replace every occurrence. Left out or false,"
                        " old_text must occur exactly once.",
                        "type": "boolean",
                    },
                },
                "required": ["new_text", "old_text", "path"],
                "type": "object",
            },
        },
        "type": "function",
    },
    {
        "function": {
            "description": (
                "Add text to the end of a text file in this project, creating the file and its"
                " folders if they don't exist. If the file doesn't end with a line break, one is"
                " added first. Use it to write a long file in parts. Each append saves a new"
                " version, and the earlier one stays in the file's history. Text files up to"
                " 1 MB."
            ),
            "name": "append_file",
            "parameters": {
                "additionalProperties": False,
                "properties": {
                    "path": {
                        "description": "The file's path in the project, like notes/log.md.",
                        "type": "string",
                    },
                    "text": {"description": "The text to add.", "type": "string"},
                },
                "required": ["path", "text"],
                "type": "object",
            },
        },
        "type": "function",
    },
]


def test_the_write_definitions_are_pinned_and_follow_the_reads_unchanged() -> None:
    for pictures in (False, True):
        reads = tools.definitions(pictures=pictures)
        both = tools.definitions(pictures=pictures, writes=True)
        # The reads byte for byte, the three writes after them (then the
        # message tools, pinned with them).
        assert json.dumps(both[: len(reads)]) == json.dumps(reads)
        assert both[len(reads) : len(reads) + 3] == WRITE_DEFINITIONS
        assert [item["function"]["name"] for item in both[len(reads) + 3 :]] == list(
            tools.MESSAGE_TOOL_NAMES
        )
        text = json.dumps(both)
        assert text == json.dumps(both, sort_keys=True)
        assert text.isascii() and not set("<>&") & set(text)
        # A chat without writes keeps its stamp: nothing re-prefills.
        assert tools.tools_hash(reads) == tools.tools_hash(tools.definitions(pictures=pictures))
        assert tools.tools_hash(both) != tools.tools_hash(reads)
    description = WRITE_DEFINITIONS[0]["function"]["description"]
    # No character count (engines escape differently), and the preview's rule.
    assert not any(ch.isdigit() for ch in description.replace("1 MB", ""))
    assert "no scripts and nothing fetched" in description
    assert "parts of a few hundred lines" in description


def test_writes_are_offered_to_a_tools_chat_on_an_endpoint_with_usage() -> None:
    project = {"project_id": "p"}
    row = {"tools": 1}
    assert tools.offered(project, row, usage=True) == tools.definitions(writes=True)
    assert tools.offered(project, row, usage=False) == tools.definitions()
    assert tools.writes_offered(project, row, usage=True)
    assert not tools.writes_offered(project, row, usage=False)
    assert not tools.writes_offered(project, {"tools": 0}, usage=True)
    assert not tools.writes_offered({"project_id": None}, row, usage=True)
    assert tools.offered({"project_id": None}, row, usage=True) is None
    both = {"tools": 1, "tool_pictures": 1, "vision": 1}
    assert tools.offered(project, both, usage=True) == tools.definitions(
        pictures=True, writes=True
    )
    assert tools.offered_names(False, True)[-5:] == (
        *tools.WRITE_TOOL_NAMES,
        *tools.MESSAGE_TOOL_NAMES,
    )
    assert tools.WRITE_FILE not in tools.offered_names(True, False)


def test_write_calls_have_their_summaries_and_their_log_names() -> None:
    assert tools.call_summary(call("write_file", {"path": "a.md"})) == "Writing a.md"
    assert tools.call_summary(call("edit_file", {"path": "a.md"})) == "Editing a.md"
    assert tools.call_summary(call("append_file", {"path": "a.md"})) == "Extending a.md"
    assert tools.call_summary(call("append_file", {})) == "Extending a file"
    for name in tools.WRITE_TOOL_NAMES:
        assert tools.log_name(name) == name
    assert tools.log_name("delete_file") == "unknown"


# --- dispatch and arguments ------------------------------------------------------------


async def test_a_write_call_in_a_chat_without_writes_is_no_such_tool(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    result = await write(
        app, conn, project_id, "write_file", {"path": "a.md", "content": "x"}, writes=False
    )
    assert result.outcome == "error:unknown_tool"
    assert "there is no tool named write_file" in result.content
    assert "write_file" not in result.content.split("the tools are")[1]
    assert await rows_of(app) == (0, 0)
    offered = await write(app, conn, project_id, "list_files", {"path": "zz/"})
    assert "the tools are" not in offered.content  # a real call, not a refusal of the name
    unknown = await write(app, conn, project_id, "delete_file", {"path": "a.md"})
    assert "write_file, edit_file, append_file, list_chats and send_message" in unknown.content


async def test_replace_all_takes_booleans_and_their_words(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    await upload(client, project_id, b"a a a\n", "a.md")
    for value in (True, "true", " TRUE "):
        result = await write(
            app,
            conn,
            project_id,
            "edit_file",
            {"path": "a.md", "old_text": "a", "new_text": "b", "replace_all": value},
        )
        assert result.ok and result.written is not None
        assert result.written.replacements == 3
    for value in (False, "false", None):
        result = await write(
            app,
            conn,
            project_id,
            "edit_file",
            {"path": "a.md", "old_text": "a", "new_text": "b", "replace_all": value},
        )
        assert result.outcome == "error:ambiguous", value
    bad = await write(
        app,
        conn,
        project_id,
        "edit_file",
        {"path": "a.md", "old_text": "a", "new_text": "b", "replace_all": "yes"},
    )
    assert bad.outcome == "error:bad_arguments" and "replace_all must be true or false" in (
        bad.content
    )
    missing = await write(app, conn, project_id, "edit_file", {"path": "a.md", "old_text": "a"})
    assert "edit_file needs new_text" in missing.content


async def test_a_write_too_long_for_one_call_says_to_write_in_parts(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    oversize = tools.StepCall(0, "c", "write_file", "{}", "{", None, True)
    result = await tools.run_call(ctx(app, conn, project_id), oversize)
    assert result.outcome == "error:too_long"
    assert result.content == (
        "Error: the content was too long for one call (at most"
        f" {upstream.TOOL_ARGUMENTS_MAX_CHARS:,} characters of arguments). Write the file in"
        " parts: write_file with the first part, then append_file with the rest."
    )


# --- a runner computes and places, never a row -----------------------------------------


async def test_write_file_makes_a_new_file_and_its_folders_without_a_row(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    live: set[str] = set()
    step = tools.StepWrites(limit=32)
    result = await write(
        app,
        conn,
        project_id,
        "write_file",
        {"path": "notes/sub/plan.md", "content": "one\ntwo\n"},
        step=step,
        live=live,
    )
    assert result.ok and result.summary == "Created notes/sub/plan.md"
    written = result.written
    assert written is not None
    assert (written.action, written.path, written.entry_id, written.parent_id) == (
        "created",
        "notes/sub/plan.md",
        None,
        None,
    )
    assert [name for name, _ in written.missing] == ["notes", "sub"]
    assert written.cost == 3 and written.lines == 2 and written.encoding == "utf-8"
    # Placed before any row names it, registered live and on the step.
    assert step.placed == [written.blob_id] and live == {written.blob_id}
    blob = filestore.blob_path(app.state.settings.data_dir, written.blob_id)
    assert blob.read_bytes() == b"one\ntwo\n"
    assert await rows_of(app) == (0, 0)
    # The draft is sized for the longest text the commit may give it.
    final, _ = tools.written_result(
        written, path=written.path, number=1, parent_number=None, folders=["notes/", "notes/sub/"]
    )
    assert final == (
        "Created notes/sub/plan.md (version 1, 2 lines, 8 B). Created the folders notes/ and"
        " notes/sub/."
    )
    assert len(result.content) >= len(final)
    for code, facts in (
        ("quota", {"used": 1 << 40, "quota": 1 << 40}),
        ("too_many", {"scope": "entries"}),
        ("changed", {"chained": True}),
    ):
        refusal = tools.commit_refusal(code, written, **facts).content
        assert tools.result_tokens(result.content) >= tools.result_tokens(refusal), code


async def test_the_same_bytes_write_nothing_and_count_nothing(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    await upload(client, project_id, b"same\n", "a.md")
    step = tools.StepWrites(limit=32)
    result = await write(
        app, conn, project_id, "write_file", {"path": "a.md", "content": "same\n"}, step=step
    )
    assert result.ok and result.written is None and step.placed == []
    assert result.content == (
        "a.md already has exactly this content (version 1); nothing was written."
    )
    assert result.summary == "No change to a.md"


async def test_only_text_files_are_changed(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    await upload(client, project_id, simple_pdf(2), "doc.pdf")
    await upload(client, project_id, png_bytes(), "pic.png")
    await upload(client, project_id, b"\x00\x01\x02binary", "blob.bin")
    await folder(client, project_id, "docs")
    step = tools.StepWrites(limit=32)
    for path, kind in (("doc.pdf", "a PDF"), ("pic.png", "an image"), ("blob.bin", "a file no")):
        for name, arguments in (
            ("write_file", {"path": path, "content": "text"}),
            ("append_file", {"path": path, "text": "text"}),
            ("edit_file", {"path": path, "old_text": "a", "new_text": "b"}),
        ):
            result = await write(app, conn, project_id, name, arguments, step=step)
            assert result.outcome == "error:not_text", (path, name)
            assert result.content.startswith(f"Error: {path} is {kind}")
            assert "models can change text files only. Write to a new name instead." in (
                result.content
            )
    folder_write = await write(
        app, conn, project_id, "write_file", {"path": "docs", "content": "x"}, step=step
    )
    assert folder_write.outcome == "error:is_folder"
    assert "docs/ is a folder; write_file needs a file's path, like docs/notes.md." in (
        folder_write.content
    )
    assert step.placed == []


async def test_a_text_starting_like_a_pdf_stays_text(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    result = await write(
        app, conn, project_id, "write_file", {"path": "x.txt", "content": "%PDF-1.4 not really"}
    )
    assert result.ok and result.written is not None and result.written.encoding == "utf-8"


async def test_the_size_bounds(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    big = b"x" * (MIB + 1)
    await upload(client, project_id, big, "big.txt")
    await upload(client, project_id, b"y" * (MIB - 10), "near.txt")
    for name, arguments in (
        ("append_file", {"path": "big.txt", "text": "more"}),
        ("edit_file", {"path": "big.txt", "old_text": "x", "new_text": "z"}),
    ):
        result = await write(app, conn, project_id, name, arguments)
        assert result.outcome == "error:too_large"
        assert result.content == "Error: big.txt is 1 MB; models can change text files up to 1 MB."
    # A rewrite of a larger file is allowed: only its head is read.
    rewrite = await write(app, conn, project_id, "write_file", {"path": "big.txt", "content": "z"})
    assert rewrite.ok and rewrite.written is not None and rewrite.written.action == "written"
    grown = await write(
        app, conn, project_id, "append_file", {"path": "near.txt", "text": "z" * 100}
    )
    assert grown.outcome == "error:too_large"
    assert "the result would be 1 MB; models can change text files up to 1 MB." in grown.content


async def test_an_edit_that_would_grow_past_the_limit_is_refused_on_the_pool_unbuilt(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = await new_project(client)
    await upload(client, project_id, b"a\n" * (MIB // 2), "lines.txt")
    threads: list[str] = []
    apply_edit = filestore.apply_edit

    def spied(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.current_thread().name)
        return apply_edit(*args, **kwargs)

    monkeypatch.setattr(filestore, "apply_edit", spied)
    arguments = {"path": "lines.txt", "old_text": "a", "new_text": "b" * 300, "replace_all": True}
    tracemalloc.start()
    try:
        result = await write(app, conn, project_id, "edit_file", arguments)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result.outcome == "error:too_large"
    assert result.content == (
        "Error: the result would be over 1 MB; models can change text files up to 1 MB. Write a"
        " new file instead."
    )
    # Built whole and encoded, it would take over 300 MB.
    assert peak < 16 * MIB
    assert threads and all(name.startswith("tools") for name in threads)


async def test_text_a_file_cant_store_is_refused(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    for text in ("a\x00b", "half \ud800 pair"):
        result = await write(
            app, conn, project_id, "write_file", {"path": "a.md", "content": text}
        )
        assert result.outcome == "error:bad_text"
        assert result.content == (
            "Error: the text contains a character a text file can't store (a NUL, or half of a"
            " surrogate pair)."
        )


# --- edit_file: the text as read_file shows it -------------------------------------------


async def test_the_edit_misses(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    await upload(client, project_id, b"alpha beta\ngamma  delta\nbeta\n", "a.md")

    async def edit(old: str, new: str, **extra: Any) -> tools.ToolResult:
        arguments = {"path": "a.md", "old_text": old, "new_text": new, **extra}
        return await write(app, conn, project_id, "edit_file", arguments)

    none = await edit("gamma delta", "x")
    assert none.outcome == "error:no_match"
    assert none.content == (
        "Error: old_text was not found in a.md (version 1). Read the file again and copy the text"
        " exactly, including spaces and line breaks. A near match that differs only in spaces or"
        " line breaks starts at line 2."
    )
    assert (await edit("nowhere", "x")).content.endswith("including spaces and line breaks.")
    many = await edit("beta", "x")
    assert many.outcome == "error:ambiguous"
    assert "old_text occurs more than once in a.md. Include more of the surrounding lines" in (
        many.content
    )
    assert (await edit("", "x")).content == (
        "Error: old_text is empty; to add to the end use append_file."
    )
    assert (await edit("beta", "beta")).content == "Error: old_text and new_text are the same."
    assert (await edit("a\r\nb", "a\nb")).outcome == "error:no_change"
    missing = await write(
        app, conn, project_id, "edit_file", {"path": "zz/b.md", "old_text": "a", "new_text": "b"}
    )
    assert missing.outcome == "error:not_found"
    assert missing.content.endswith(
        "Folders are created for you only by write_file and append_file."
    )


async def test_a_crlf_file_is_edited_byte_exact_outside_the_span(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    original = b"one\r\ntwo\r\nthree\nfour\r\n"
    await upload(client, project_id, original, "a.txt")
    result = await write(
        app,
        conn,
        project_id,
        "edit_file",
        {"path": "a.txt", "old_text": "two\nthree", "new_text": "2\n3\n3.5"},
    )
    assert result.ok and result.written is not None
    # The majority ending for the new breaks; everything else as it was.
    assert result.written.data == b"one\r\n2\r\n3\r\n3.5\nfour\r\n"
    assert (result.written.added, result.written.removed) == (3, 2)
    rewrite = await write(
        app, conn, project_id, "write_file", {"path": "a.txt", "content": "x\ny\n"}
    )
    assert rewrite.written is not None and rewrite.written.data == b"x\r\ny\r\n"


@pytest.mark.parametrize(
    ("encoding", "bom"),
    [
        ("utf-16-be", codecs.BOM_UTF16_BE),
        ("utf-16-le", codecs.BOM_UTF16_LE),
        ("utf-32-be", codecs.BOM_UTF32_BE),
        ("utf-32-le", codecs.BOM_UTF32_LE),
        ("utf-8", codecs.BOM_UTF8),
    ],
)
async def test_an_edit_keeps_the_encoding_and_the_boms_byte_order(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection, encoding: str, bom: bytes
) -> None:
    project_id = await new_project(client)
    before = "héllo wörld\nsecond line\n"
    await upload(client, project_id, bom + before.encode(encoding), "a.txt")
    result = await write(
        app,
        conn,
        project_id,
        "edit_file",
        {"path": "a.txt", "old_text": "wörld", "new_text": "wæreld"},
    )
    assert result.ok and result.written is not None
    assert result.written.data == bom + before.replace("wörld", "wæreld").encode(encoding)


async def test_append_adds_a_line_break_first_and_creates_a_missing_file(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    await upload(client, project_id, b"first", "log.md")
    await upload(client, project_id, b"a\r\nb\r\n", "crlf.md")
    appended = await write(
        app, conn, project_id, "append_file", {"path": "log.md", "text": "second\nthird\n"}
    )
    assert appended.written is not None
    assert appended.written.data == b"first\nsecond\nthird\n"
    assert (appended.written.action, appended.written.appended) == ("appended", 2)
    assert appended.summary == "Extended log.md"
    crlf = await write(app, conn, project_id, "append_file", {"path": "crlf.md", "text": "c\n"})
    assert crlf.written is not None and crlf.written.data == b"a\r\nb\r\nc\r\n"
    new = await write(app, conn, project_id, "append_file", {"path": "new/log.md", "text": "x"})
    assert new.written is not None
    assert (new.written.action, new.written.data, new.written.cost) == ("created", b"x", 2)
    assert new.summary == "Created new/log.md"


# --- chaining within a step ----------------------------------------------------------------


async def test_writes_in_one_step_chain_on_each_others_pending_results(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    await upload(client, project_id, b"a\nb\n", "a.md")
    step = tools.StepWrites(limit=32)

    async def run(name: str, arguments: dict[str, Any]) -> tools.ToolResult:
        result = await write(app, conn, project_id, name, arguments, step=step)
        if result.written is not None:
            step.record(result.written)
        return result

    first = await run("edit_file", {"path": "a.md", "old_text": "a", "new_text": "A"})
    second = await run("edit_file", {"path": "a.md", "old_text": "b", "new_text": "B"})
    assert first.written is not None and second.written is not None
    assert not first.written.chained and second.written.chained
    assert second.written.data == b"A\nB\n"
    # Nothing new to write: no blob, and its text waits for the number.
    again = await run("write_file", {"path": "a.md", "content": "A\nB\n"})
    assert again.written is not None and again.written.noop and again.written.blob_id is None
    # A new file in the step, then more of it: one folder counted once.
    created = await run("write_file", {"path": "n/x.md", "content": "1\n"})
    more = await run("append_file", {"path": "n/x.md", "text": "2\n"})
    other = await run("write_file", {"path": "n/y.md", "content": "3\n"})
    assert created.written is not None and more.written is not None and other.written is not None
    assert more.written.chained and more.written.data == b"1\n2\n" and more.written.cost == 1
    assert (created.written.cost, other.written.cost) == (2, 1)
    assert step.pending == 1 + 1 + 2 + 1 + 1
    assert len(step.placed) == 5


# --- the budget, the disk, the deadline ----------------------------------------------------


async def test_the_change_budget_is_counted_before_a_call_runs(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    used = tools.StepWrites(committed=5, limit=5)
    spent = await write(
        app, conn, project_id, "write_file", {"path": "a.md", "content": "x"}, step=used
    )
    assert spent.outcome == "error:changes_exhausted"
    assert spent.content == tools.changes_text(5) == (
        "Not written: this reply has made 5 file changes, the most one reply may. Don't call"
        " write_file, edit_file or append_file again in this reply: answer now, saying what you"
        " changed and what is left; the user can ask for the rest in their next message."
    )
    short = tools.StepWrites(committed=3, limit=5)
    deep = await write(
        app, conn, project_id, "write_file", {"path": "a/b/c/d.md", "content": "x"}, step=short
    )
    assert deep.outcome == "error:changes_short"
    # Smaller writes may still run: no "don't call" while some are left.
    assert deep.content == (
        "Not written: this call needs 4 file changes (the file and each new folder), and this"
        " reply has 2 left of the 5 one reply may. Write into a folder that exists, or answer"
        " now, saying what you changed and what is left; the user can ask for the rest in their"
        " next message."
    )
    fits = await write(
        app, conn, project_id, "write_file", {"path": "a/d.md", "content": "x"}, step=short
    )
    assert fits.ok
    assert used.placed == [] and short.placed == [fits.written.blob_id]  # type: ignore[union-attr]
    # The last ones taken by this step's own calls, not yet stored: short, not used up.
    short.record(fits.written)  # type: ignore[arg-type]
    taken = await write(
        app, conn, project_id, "write_file", {"path": "e.md", "content": "x"}, step=short
    )
    # Its own outcome: it tells the model to stop only once those are stored.
    assert short.left == 0 and taken.outcome == "error:changes_taken"
    assert {spent.outcome, taken.outcome} == tools.WRITES_STOPPED
    assert deep.outcome not in tools.WRITES_STOPPED
    assert taken.content == (
        "Not written: the calls before this one in this step take the last of the 5 file changes"
        " one reply may. Don't call write_file, edit_file or append_file again in this reply:"
        " answer now, saying what you changed and what is left; the user can ask for the rest in"
        " their next message."
    )
    assert tools.changes_text(1).startswith("Not written: this reply has made 1 file change,")


async def test_a_write_that_may_take_the_last_change_drafts_room_for_its_note(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    arguments = {"path": "a.md", "content": "x"}
    last = await write(
        app, conn, project_id, "write_file", arguments, step=tools.StepWrites(committed=4, limit=5)
    )
    spare = await write(
        app, conn, project_id, "write_file", arguments, step=tools.StepWrites(committed=3, limit=5)
    )
    assert last.written is not None and spare.written is not None
    final, _ = tools.written_result(last.written, path="a.md", number=1, parent_number=None)
    noted = f"{final}\n{tools.last_change_note(5)}"
    assert len(last.content) >= len(noted)
    assert tools.result_tokens(last.content) >= tools.result_tokens(noted)
    assert len(spare.content) < len(noted)
    assert tools.last_change_note(5).startswith("[This reply has now made 5 file changes,")
    # A new folder is a change of its own: this write takes the last two.
    deep = {"path": "zz/a.md", "content": "x"}
    both = await write(
        app, conn, project_id, "write_file", deep, step=tools.StepWrites(committed=3, limit=5)
    )
    room = await write(
        app, conn, project_id, "write_file", deep, step=tools.StepWrites(committed=2, limit=5)
    )
    assert both.written is not None and both.written.cost == 2 and room.written is not None
    made, _ = tools.written_result(
        both.written, path="zz/a.md", number=1, parent_number=None, folders=["zz/"]
    )
    noted = f"{made}\n{tools.last_change_note(5)}"
    assert len(both.content) >= len(noted)
    assert tools.result_tokens(both.content) >= tools.result_tokens(noted)
    assert len(room.content) < len(noted)


async def test_low_disk_and_a_slow_blob_write_leave_nothing(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = await new_project(client)
    real_ok = filestore.disk_ok
    monkeypatch.setattr(filestore, "disk_ok", lambda *args, **kwargs: False)
    step = tools.StepWrites(limit=32)
    low = await write(
        app, conn, project_id, "write_file", {"path": "a.md", "content": "x"}, step=step
    )
    assert low.outcome == "error:low_disk"
    assert low.content == (
        "Error: Not written: the server is low on disk space, so file changes are paused. Tell"
        " the user."
    )
    assert step.placed == []
    monkeypatch.setattr(filestore, "disk_ok", real_ok)

    real_write = filestore.write_text_blob

    def late(data_dir: Any, blob_id: str, data: bytes, **kwargs: Any) -> bool:
        return real_write(data_dir, blob_id, data, deadline=0.0, cancel=kwargs["cancel"])

    monkeypatch.setattr(filestore, "write_text_blob", late)
    slow = await write(
        app, conn, project_id, "write_file", {"path": "a.md", "content": "x"}, step=step
    )
    assert slow.outcome == "error:timed_out"
    assert slow.content == "Error: Not written: saving a.md took too long. Try again."
    # Recorded before the write, for the step to release; nothing placed.
    assert len(step.placed) == 1
    assert not filestore.blob_path(app.state.settings.data_dir, step.placed[0]).exists()


async def test_the_runner_writes_no_row_even_for_a_rewrite(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    await upload(client, project_id, b"v1\n", "a.md")
    before = await rows_of(app)
    result = await write(app, conn, project_id, "write_file", {"path": "a.md", "content": "v2\n"})
    assert result.written is not None and result.written.base_number == 1
    assert await rows_of(app) == before
    assert not conn.in_transaction


# --- wording: the early ends, the files, the stand-in, flattening --------------------------


FILES = {
    "undone": [{"file_id": "a", "path": "notes/plan.md"}],
    "to_later": [
        {"file_id": "b", "path": "b.md", "to_number": 3, "by": {"kind": "you"}},
    ],
    "removed": [{"file_id": "c", "path": "new/c.md"}, {"file_id": "d", "path": "old/c.md"}],
    "kept": [
        {
            "file_id": "e",
            "path": "e.md",
            "why": "changed",
            "by": {"kind": "chat", "conversation_id": "x", "title": "A planner with a long title"},
        },
        {"file_id": "f", "path": "f.md", "why": "moved"},
    ],
    "lost": [{"file_id": "g", "path": "g.md", "why": "base_deleted"}],
    "dropped": [],
}


def test_the_file_sentences_name_each_outcome() -> None:
    assert toolloop.file_sentences(FILES) == (
        "The reply's change to “plan.md” was undone; the file's History keeps what the reply"
        " wrote. “new/c.md” and “old/c.md”, which the reply created, were deleted. “b.md” went"
        " back to your change (version 3). “e.md” was left as it is: “A planner with a long"
        " ti…” changed it since. “f.md” was left as it is: you renamed or moved it since. “g.md”"
        " couldn't be put back: its earlier version was deleted."
    )
    assert toolloop.file_sentences(None) == ""
    assert toolloop.file_sentences({name: [] for name in filestore.REPORT_LISTS}) == ""
    many = {"undone": [{"file_id": str(n), "path": f"{n}.md"} for n in range(5)]}
    assert toolloop.file_sentences(many).startswith(
        "The reply's changes to “0.md”, “1.md”, “2.md” and 2 more were undone;"
    )


def test_an_early_end_says_what_became_of_the_files() -> None:
    plain = toolloop.end_detail(toolloop.STEP_LIMIT, 20, 20)
    assert "Nothing was kept" in plain
    files = {"undone": [{"file_id": "a", "path": "a.md"}]}
    detail = toolloop.end_detail(toolloop.STEP_LIMIT, 20, 20, files=files)
    assert detail == (
        "Stopped: the reply was still using tools after 20 steps, the most allowed. Your message"
        " is back in the composer. The reply's change to “a.md” was undone; the file's History"
        " keeps what the reply wrote. Try asking for less at once."
    )
    guard = toolloop.end_detail(toolloop.LOOP_GUARD, 3, 20, files=files)
    assert "Nothing was kept" not in guard and guard.endswith("Try rephrasing.")
    pending = toolloop.end_detail(toolloop.OUT_OF_ROOM, 2, 20, files=files, pending=True)
    assert pending == (
        "Ran out of room after 2 steps: what it read didn't fit in this chat. The reply couldn't"
        " be taken back just now, so it and its file changes are still here. Press Undo to try"
        " again."
    )
    # The change limit's end keeps the reply: a notice on its done, never an early end's detail.
    assert toolloop.kept_notice(32) == {
        "code": "changes_limit",
        "detail": (
            "This reply stopped at its limit of 32 file changes. The files it changed are kept;"
            " ask for the rest in your next message."
        ),
    }
    assert toolloop.kept_notice(1)["detail"].startswith(
        "This reply stopped at its limit of 1 file change."
    )


def test_the_stand_in_and_the_flattened_line_never_carry_the_content() -> None:
    body = "".join(f"line {n}\n" for n in range(200))
    arguments = json.dumps({"path": "a.md", "content": body})
    stored = {"id": "c", "name": "write_file", "arguments": arguments}
    replayed = toolloop.replayed_call(stored, number=4)
    assert json.loads(replayed["arguments"]) == {
        "path": "a.md",
        "content": "[200 lines, 1.7 KB, saved as version 4 of a.md; read_file shows them]",
    }
    assert "saved to a.md" in json.loads(toolloop.replayed_call(stored)["arguments"])["content"]
    # Shorter than its stand-in: replayed as stored.
    short = {"id": "c", "name": "append_file", "arguments": '{"path": "a.md", "text": "hi"}'}
    assert toolloop.replayed_call(short, number=2) is short
    edit = {
        "id": "c",
        "name": "edit_file",
        "arguments": json.dumps({"path": "a.md", "old_text": body, "new_text": "x"}),
    }
    assert toolloop.replayed_call(edit, number=2) is edit
    # Spelled as stored: a path outside ASCII isn't escaped (six characters
    # each, said twice), and the whole arguments must come out shorter.
    path = "笔记/" + "计划书" * 10 + ".md"
    wide = {
        "id": "c",
        "name": "write_file",
        "arguments": json.dumps({"path": path, "content": "字" * 120}, ensure_ascii=False),
    }
    replayed_wide = toolloop.replayed_call(wide, number=2)["arguments"]
    assert "saved as version 2 of " + path in replayed_wide and "\\u" not in replayed_wide
    assert len(replayed_wide) < len(wide["arguments"])
    n = next(n for n in range(40, 200) if len(toolloop.stand_in("x" * n, "a.md", number=2)) < n)
    tight = {
        "id": "c",
        "name": "write_file",
        "arguments": json.dumps({"path": "a.md", "content": "x" * n}, separators=(",", ":")),
    }
    assert toolloop.replayed_call(tight, number=2) is tight
    assert toolloop.called_line(stored) == "[Called write_file on a.md: 200 lines, 1.7 KB]"
    appended = {**stored, "name": "append_file"}
    appended["arguments"] = json.dumps({"path": "l.md", "text": body})
    assert toolloop.called_line(appended) == "[Called append_file on l.md: 200 lines]"
    edited = toolloop.called_line(edit)
    assert edited.startswith('[Called edit_file on a.md: replace "line 0\\nline 1')
    assert edited.endswith('…" with "x"]') and len(edited) < 400
    every = {"path": "a.md", "old_text": "a", "new_text": "b", "replace_all": True}
    everywhere = {**edit, "arguments": json.dumps(every)}
    assert toolloop.called_line(everywhere) == (
        '[Called edit_file on a.md: replace every "a" with "b"]'
    )
    broken = {"id": "c", "name": "write_file", "arguments": "{}"}
    broken["raw_arguments"] = '{"content": "sec'
    assert toolloop.called_line(broken) == "[Called write_file with arguments that weren't valid]"


def test_the_refusal_floors_cover_what_a_call_is_answered_with_unrun() -> None:
    assert tools.refusal_text("read_file", writes=False) == tools.NO_ROOM_TEXT
    write_floor = tools.refusal_text("write_file", writes=True, limit=200)
    spent_floor = tools.refusal_text("write_file", writes=True, limit=200, exhausted=True)
    read_floor = tools.refusal_text("read_file", writes=True)
    for text in (tools.NO_ROOM_WRITE_TEXT, tools.NO_USAGE_TEXT):
        assert tools.result_tokens(write_floor) >= tools.result_tokens(text)
    assert spent_floor == tools.changes_text(200)
    # Longer than the room check's floor: counted only where no room check follows.
    assert tools.result_tokens(spent_floor) > tools.RESULT_FLOOR_TOKENS > tools.result_tokens(
        write_floor
    )
    for text in (tools.NO_ROOM_TEXT, tools.DEFERRED_TEXT):
        assert tools.result_tokens(read_floor) >= tools.result_tokens(text)
    written = dataclasses.replace(
        tools._stub(
            "write_file", "a.md", filestore.WriteTarget(path="a.md", name="a.md", key="a.md")
        ),
        blob_id="b",
    )
    assert tools.commit_refusal("gone", written).content == (
        "Error: Not written: a.md was deleted while this call ran."
    )


async def test_the_runner_places_nothing_when_its_result_has_no_room(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project_id = await new_project(client)
    step = tools.StepWrites(limit=32)
    result = await tools.run_call(
        ctx(app, conn, project_id),
        call("write_file", {"path": "notes/a.md", "content": "x" * 100}),
        budget_tokens=45,
        writes=step,
    )
    assert result.content.startswith("Not written: this conversation has no room left")
    assert result.written is None and step.placed == []
