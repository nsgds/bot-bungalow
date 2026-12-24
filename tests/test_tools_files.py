"""The file tools' reading side: paths resolved by the store's own name rule
in one statement scoped by project and owner, the latest visible version,
list_files' order, forks and breadth-first cut, read_lines over every
encoding with its budgets, totals, deadline and cancel flag and memory
bound, search_text's literal matching and budgets, the runners' wording
and errors, the pool's pick-up deadline and cancel flag, the catch-all,
the definitions as sent, and a read that writes nothing."""

import asyncio
import json
import logging
import sqlite3
import threading
import time
import tracemalloc
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import as_user, png_bytes
from fastapi import FastAPI
from pdf_fixtures import simple_pdf
from test_files_upload import execute, new_project, put_file, query

from bungalow import filestore, gates, tools
from bungalow.db import connect, db_path
from bungalow.upstream import StepCall

NFD_ACUTE = chr(0x301)
SURROGATE = chr(0xD800)


def fullwidth(text: str) -> str:
    return "".join(chr(0xFF00 + ord(ch) - 0x20) for ch in text)


@pytest.fixture
async def conn(app: FastAPI) -> AsyncIterator[aiosqlite.Connection]:
    connection = await connect(db_path(app.state.settings.data_dir))
    try:
        yield connection
    finally:
        await connection.close()


async def upload(
    client: httpx.AsyncClient,
    project_id: str,
    data: bytes,
    name: str,
    *,
    folder_id: str | None = None,
    uid: str = "alice",
    on_conflict: str | None = None,
) -> dict[str, Any]:
    response = await put_file(
        client, project_id, data, name, uid=uid, folder_id=folder_id, on_conflict=on_conflict
    )
    assert response.status_code in (200, 201), response.text
    return response.json()["entry"]


async def folder(
    client: httpx.AsyncClient,
    project_id: str,
    name: str,
    parent: str | None = None,
    uid: str = "alice",
) -> str:
    response = await client.post(
        f"/api/projects/{project_id}/folders",
        json={"name": name, "parent_id": parent},
        headers=as_user(uid),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def call(name: str, arguments: Any = None, *, raw: str | None = None) -> StepCall:
    if raw is not None:
        return StepCall(0, "call_x", name, "{}", raw, None, False)
    arguments = {} if arguments is None else arguments
    return StepCall(0, "call_x", name, json.dumps(arguments), None, arguments, False)


def context(
    app: FastAPI, conn: aiosqlite.Connection, project_id: str, *, vision: bool = True
) -> tools.ToolContext:
    return tools.ToolContext(conn, app.state.settings.data_dir, project_id, "alice", vision)


async def run(
    app: FastAPI,
    conn: aiosqlite.Connection,
    project_id: str,
    name: str,
    arguments: Any = None,
    *,
    vision: bool = True,
    **kwargs: Any,
) -> tools.ToolResult:
    return await tools.run_call(
        context(app, conn, project_id, vision=vision), call(name, arguments), **kwargs
    )


async def resolve(
    conn: aiosqlite.Connection, project_id: str, raw: object, want: str = "file", uid: str = "alice"
) -> filestore.Resolved:
    return await filestore.resolve_path(conn, project_id, uid, raw, want=want)


# --- paths ---------------------------------------------------------------------------


async def test_paths_resolve_by_the_stores_name_rule(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    notes = await folder(client, project, "Notes")
    street = await folder(client, project, "Straße")
    await upload(client, project, b"plan", "Todo.md", folder_id=notes)
    await upload(client, project, b"menu", "café.md", folder_id=street)
    for raw in (
        "Notes/Todo.md",
        "notes/todo.md",
        "NOTES/TODO.MD",
        "/notes/todo.md",
        "./notes/todo.md",
        "  notes/todo.md  ",
        "notes//todo.md",
        f"{fullwidth('notes')}/todo.md",
    ):
        resolved = await resolve(conn, project, raw)
        assert resolved.problem is None, raw
        assert resolved.entry is not None and resolved.entry.path == "Notes/Todo.md", raw
        assert resolved.entry.kind == "file"
    for raw in ("STRASSE/café.md", f"strasse/cafe{NFD_ACUTE}.md"):
        resolved = await resolve(conn, project, raw)
        assert resolved.entry is not None and resolved.entry.path == "Straße/café.md", raw
    for raw in ("notes", "notes/", "/Notes/"):
        resolved = await resolve(conn, project, raw, want="folder")
        assert resolved.entry is not None and resolved.entry.path == "Notes/", raw
    for raw in ("", "/", ".", "  ", "//", "///", "////", ".///"):
        assert await resolve(conn, project, raw, want="folder") == filestore.Resolved(None)
        assert (await resolve(conn, project, raw, want="any")).entry is None
        assert (await resolve(conn, project, raw)).problem == "root"


async def test_paths_that_cant_resolve_say_why(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    notes = await folder(client, project, "Notes")
    await upload(client, project, b"plan", "Todo.md", folder_id=notes)
    cases: list[tuple[object, str, str]] = [
        (42, "file", "not_text"),
        ("a" * (filestore.PATH_MAX_CHARS + 1), "file", "too_long"),
        (f"notes/{SURROGATE}.md", "file", "bad_character"),
        ("notes/../Todo.md", "file", "goes_up"),
        ("..", "any", "goes_up"),
        ("notes\\todo.md", "file", "invalid_name"),
        ("/".join(["a"] * 18), "file", "too_deep"),
        ("notes", "file", "is_folder"),
        ("notes/todo.md", "folder", "is_file"),
        ("notes/todo.md/", "any", "is_file"),
    ]
    for raw, want, problem in cases:
        assert (await resolve(conn, project, raw, want)).problem == problem, raw
    invalid = await resolve(conn, project, "notes\\todo.md")
    assert (invalid.reason, invalid.segment) == ("slash", "notes\\todo.md")
    through = await resolve(conn, project, "notes/TODO.md/deeper.md")
    assert (through.problem, through.found) == ("through_file", "Notes/Todo.md")
    # The deepest prefix that resolved, in the stored spelling.
    missing = await resolve(conn, project, "NOTES/missing.md")
    assert (missing.problem, missing.found, missing.segment) == (
        "not_found",
        "Notes/",
        "missing.md",
    )
    at_root = await resolve(conn, project, "Elsewhere/x.md")
    assert (at_root.problem, at_root.found, at_root.segment) == ("not_found", "", "Elsewhere")
    # 17 segments is the deepest a path can go: not found here, not refused.
    assert (await resolve(conn, project, "/".join(["a"] * 17))).problem == "not_found"


async def test_another_owners_project_is_unreachable(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    alices = await new_project(client)
    notes = await folder(client, alices, "Notes")
    await upload(client, alices, b"plan", "Plan.md", folder_id=notes)
    bobs = await new_project(client, uid="bob")
    assert (await resolve(conn, alices, "Notes/Plan.md")).problem is None
    # The owner is in the SQL, not only the project id.
    assert (await resolve(conn, alices, "Notes/Plan.md", uid="bob")).problem == "not_found"
    assert (await resolve(conn, bobs, "Notes/Plan.md", uid="bob")).problem == "not_found"
    assert await filestore.latest_versions(conn, alices, "bob") == {}
    assert await filestore.project_tree(conn, alices, "bob") == []


class _Racing:
    """A connection whose second statement first renames a folder — what a
    walk that looked segments up one by one would see mid-way."""

    def __init__(self, db: aiosqlite.Connection, move: Any) -> None:
        self.db = db
        self.move = move
        self.statements = 0

    def execute(self, sql: str, params: Any = ()) -> Any:
        racing = self

        class Statement:
            async def __aenter__(self) -> Any:
                racing.statements += 1
                if racing.statements == 2:
                    await racing.move()
                self.inner = racing.db.execute(sql, params)
                return await self.inner.__aenter__()

            async def __aexit__(self, *exc: object) -> Any:
                return await self.inner.__aexit__(*exc)

        return Statement()


async def test_a_move_mid_walk_cant_produce_a_path_that_never_existed(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    box = await folder(client, project, "A")
    await upload(client, project, b"f", "f.md", folder_id=box)

    async def move() -> None:
        await execute(
            app,
            "UPDATE project_entries SET name = 'Z', name_key = 'z' WHERE id = ?",
            box,
        )

    racing = _Racing(conn, move)
    resolved = await filestore.resolve_path(racing, project, "alice", "A/f.md", want="file")  # type: ignore[arg-type]
    assert racing.statements == 1
    assert resolved.entry is not None and resolved.entry.path == "A/f.md"


async def test_the_latest_visible_version(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    first = await upload(client, project, b"one", "v.md")
    await upload(client, project, b"two!", "v.md", on_conflict="replace")
    response = await client.post(
        f"/api/projects/{project}/files/{first['id']}/versions/{first['latest']['id']}/restore",
        headers=as_user("alice") | {"Content-Type": "application/json"},
    )
    assert response.status_code == 201, response.text
    latest = await filestore.latest_versions(conn, project, "alice", [first["id"]])
    assert latest[first["id"]]["number"] == 3
    assert latest[first["id"]]["size"] == 3
    # A hidden version is unreachable, even the highest.
    await execute(
        app,
        "UPDATE project_file_versions SET hidden_at = 't' WHERE entry_id = ? AND number = 3",
        first["id"],
    )
    assert (await filestore.latest_versions(conn, project, "alice"))[first["id"]]["number"] == 2
    # A detached version has no entry: nothing reaches it by path.
    response = await client.delete(
        f"/api/projects/{project}/entries/{first['id']}",
        headers=as_user("alice") | {"Content-Type": "application/json"},
    )
    assert response.status_code == 204
    assert await filestore.latest_versions(conn, project, "alice") == {}
    assert (await resolve(conn, project, "v.md")).problem == "not_found"
    assert await filestore.latest_versions(conn, project, "alice", []) == {}


# --- list_files ----------------------------------------------------------------------


OFFICE = b"PK\x03\x04" + b"\x00" * 64


async def test_list_files_orders_and_describes_every_file(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    zeta = await folder(client, project, "zeta")
    alpha = await folder(client, project, "Alpha")
    await upload(client, project, b"# deep\n", "inner.md", folder_id=alpha)
    await upload(client, project, b"b" * 2000, "b.md")
    await upload(client, project, b"a", "A.md")
    await upload(client, project, png_bytes((40, 30)), "photo.png")
    await upload(client, project, simple_pdf(2), "scan.pdf")
    await upload(client, project, OFFICE, "data.xlsx")
    await upload(client, project, b"caf\xe9 au lait\n", "latin.txt")
    assert zeta
    seeing = await run(app, conn, project, "list_files")
    assert seeing.ok and seeing.outcome == "ok"
    assert seeing.content.split("\n") == (
        [
            "Project files (7 files, 2 folders). Paths start at the project root.",
            "Alpha/ (folder: 1 file)",
            "Alpha/inner.md (text, 7 B, about 2 tokens, version 1)",
            "zeta/ (folder: empty)",
            "A.md (text, 1 B, about 1 token, version 1)",
            "b.md (text, 2 KB, about 500 tokens, version 1)",
            "data.xlsx (stored only, an Office document: no reader can open it)",
            "latin.txt (stored only, text that isn't UTF-8: no reader can open it)",
            (
                "photo.png (PNG image, 40x30: read_file can't read images; the user can attach it"
                " to a message for you to see)"
            ),
            (
                "scan.pdf (PDF, page count not known yet: read_file can't read PDFs; the user can"
                " attach it to a message for you to see)"
            ),
        ]
    )
    assert seeing.summary == "Listed the project (7 files, 2 folders)"
    blind = await run(app, conn, project, "list_files", vision=False)
    assert "photo.png (PNG image, 40x30: read_file can't read images; not readable by this" in (
        blind.content
    )
    assert "not readable by this model, which can't see images)" in blind.content
    one = await run(app, conn, project, "list_files", {"path": "alpha/"})
    assert one.content == (
        "Project files under Alpha/ (1 file, 0 folders). Paths start at the project root.\n"
        "Alpha/inner.md (text, 7 B, about 2 tokens, version 1)"
    )
    assert one.summary == "Listed Alpha/ (1 file, 0 folders)"
    empty = await run(app, conn, project, "list_files", {"path": "zeta"})
    assert empty.content == "Project files under zeta/: the folder is empty."
    wrong = await run(app, conn, project, "list_files", {"path": "b.md"})
    assert not wrong.ok and wrong.content == "Error: b.md is a file; use read_file."
    assert wrong.summary == "Couldn't list b.md: a file"


async def test_an_empty_project_says_so(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    result = await run(app, conn, project, "list_files")
    assert (result.ok, result.content) == (True, "The project has no files yet.")


async def test_a_listing_over_the_cap_goes_breadth_first(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    archive = await folder(client, project, "Archive")
    old = await folder(client, project, "old", archive)
    for n in range(30):
        await upload(client, project, b"x", f"note-{n:02}.md", folder_id=old)
    await upload(client, project, b"x", "readme.md", folder_id=archive)
    await upload(client, project, b"x", "top.md")
    full = await run(app, conn, project, "list_files")
    assert "Archive/old/note-29.md" in full.content
    cut = await run(app, conn, project, "list_files", budget_tokens=200)
    assert cut.ok
    lines = cut.content.split("\n")
    assert lines[0] == "Project files (32 files, 2 folders). Paths start at the project root."
    assert "Archive/ (folder: 31 files, 1 folder)" in lines
    assert "Archive/old/ (folder: 30 files, not shown)" in lines
    assert "Archive/readme.md (text, 1 B, about 1 token, version 1)" in lines
    assert "top.md (text, 1 B, about 1 token, version 1)" in lines
    assert not any("note-" in line for line in lines)
    assert lines[-1] == (
        "Call list_files with the path of a folder marked not shown to see inside it."
    )
    assert tools.result_tokens(cut.content) <= 200
    tiny = await run(app, conn, project, "list_files", budget_tokens=40)
    assert tools.result_tokens(tiny.content) <= 40


# --- read_lines ----------------------------------------------------------------------

TEXT = "naïve café — 日本語\nline two\n\nlast line"


def read(
    path: Path, encoding: str = "utf-8", first: int = 1, count: int = 100, **kw: Any
) -> filestore.LineWindow:
    kw.setdefault("max_chars", 10_000)
    kw.setdefault("max_tokens", 10_000)
    kw.setdefault("deadline", time.monotonic() + 30)
    kw.setdefault("cancel", threading.Event())
    return filestore.read_lines(path, encoding, first, count, **kw)


@pytest.mark.parametrize(
    ("encoding", "data"),
    [
        ("utf-8", TEXT.encode()),
        ("utf-8-bom", b"\xef\xbb\xbf" + TEXT.encode()),
        ("utf-16", TEXT.encode("utf-16")),
        ("utf-32", TEXT.encode("utf-32")),
    ],
)
def test_every_encoding_reads_the_same_lines(tmp_path: Path, encoding: str, data: bytes) -> None:
    path = tmp_path / "t"
    path.write_bytes(data)
    window = read(path, encoding)
    assert window.lines == ("naïve café — 日本語", "line two", "", "last line")
    assert (window.first, window.last, window.eof, window.total_lines) == (1, 4, True, 4)
    middle = read(path, encoding, first=2, count=2)
    assert middle.lines == ("line two", "")
    assert (middle.eof, middle.total_lines, middle.budget_cut) == (False, 4, False)


def test_crlf_ends_lines_and_a_lone_cr_does_not(tmp_path: Path) -> None:
    path = tmp_path / "t"
    path.write_bytes(b"one\r\ntwo\rstill two\r\nthree\n")
    assert read(path).lines == ("one", "two\rstill two", "three")


def test_an_empty_file_and_offsets_past_the_end(tmp_path: Path) -> None:
    path = tmp_path / "t"
    path.write_bytes(b"")
    empty = read(path)
    assert (empty.lines, empty.eof, empty.total_lines) == ((), True, 0)
    path.write_bytes(b"a\nb\n")
    for first in (3, 9):
        past = read(path, first=first)
        assert (past.lines, past.eof, past.total_lines) == ((), True, 2)
    path.write_bytes(b"a\nb")
    assert read(path, first=3).total_lines == 2
    assert read(path, first=2).lines == ("b",)


def test_a_budget_cut_leaves_whole_lines(tmp_path: Path) -> None:
    path = tmp_path / "t"
    path.write_bytes(b"".join(f"{n:09}\n".encode() for n in range(10)))
    window = read(path, max_chars=25)
    assert window.lines == ("000000000", "000000001")
    assert (window.budget_cut, window.line_cut, window.eof, window.total_lines) == (
        True,
        False,
        False,
        10,
    )
    # Digits count a token each, letters and the joining newline a quarter.
    assert read(path, max_tokens=19).lines == ("000000000", "000000001")
    assert read(path, max_tokens=18).lines == ("000000000",)
    path.write_bytes(b"".join(f"{chr(97 + n) * 9}\n".encode() for n in range(10)))
    assert read(path, max_tokens=5).lines == ("aaaaaaaaa", "bbbbbbbbb")
    # Wide characters count a token each.
    path.write_text("日本語日本語\nabc\n", encoding="utf-8")
    assert read(path, max_tokens=6).lines == ("日本語日本語",)
    assert read(path, max_tokens=5).line_cut


def test_a_line_too_long_to_take_after_the_window_still_counts(tmp_path: Path) -> None:
    path = tmp_path / "t"
    long = b"y" * 1_000_000
    for data, total in (
        (b"short\n" + long + b"\nthird\nfourth\n", 4),
        (b"short\n" + long, 2),
    ):
        path.write_bytes(data)
        window = read(path, max_chars=32_768, max_tokens=32_768)
        assert window.lines == ("short",)
        assert (window.budget_cut, window.line_cut, window.eof, window.total_lines) == (
            True,
            False,
            False,
            total,
        )


def test_a_line_longer_than_the_budget_is_cut_on_a_character(tmp_path: Path) -> None:
    path = tmp_path / "t"
    path.write_text("日" * 5000 + "\nnext\n", encoding="utf-8")
    window = read(path, max_chars=100)
    assert window.lines == ("日" * 100,)
    assert (window.line_cut, window.eof, window.total_lines) == (True, False, 2)
    path.write_text("x" * 50_000, encoding="utf-8")
    window = read(path, max_chars=10)
    assert (window.lines, window.line_cut, window.eof, window.total_lines) == (
        ("x" * 10,),
        True,
        True,
        1,
    )


def test_the_total_is_counted_only_so_far(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "t"
    path.write_bytes(b"line\n" * 1000)
    assert read(path, count=1).total_lines == 1000
    monkeypatch.setattr(filestore, "LINE_COUNT_TAIL_BYTES", 100)
    far = read(path, count=1)
    assert (far.total_lines, far.eof) == (None, False)


def test_the_deadline_and_the_cancel_flag_stop_a_read(tmp_path: Path) -> None:
    path = tmp_path / "t"
    path.write_bytes(b"line\n" * 10)
    with pytest.raises(filestore.ReadStopped) as stopped:
        read(path, deadline=time.monotonic() - 1)
    assert stopped.value.reason == "deadline"
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(filestore.ReadStopped) as stopped:
        read(path, cancel=cancel)
    assert stopped.value.reason == "cancelled"


def test_a_blob_gone_before_it_opens(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read(tmp_path / "missing")


def _peak(fn: Any) -> tuple[Any, int]:
    tracemalloc.start()
    try:
        result = fn()
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_a_high_offset_in_a_big_file_holds_a_chunk(tmp_path: Path) -> None:
    path = tmp_path / "big"
    with path.open("wb") as handle:
        line = b"x" * 99 + b"\n"
        for _ in range(100):
            handle.write(line * 10_000)
    window, peak = _peak(lambda: read(path, first=999_000, count=3))
    assert window.lines == ("x" * 99,) * 3
    assert window.total_lines == 1_000_000
    assert peak < 2 * 1024 * 1024, peak


def test_a_huge_single_line_before_the_window_is_never_held(tmp_path: Path) -> None:
    path = tmp_path / "one-line"
    with path.open("wb") as handle:
        for _ in range(100):
            handle.write(b"y" * (1024 * 1024))
        handle.write(b"\nx")
    window, peak = _peak(lambda: read(path, first=2, count=5))
    assert window.lines == ("x",)
    assert (window.eof, window.total_lines) == (True, 2)
    assert peak < 2 * 1024 * 1024, peak


# --- search_text ---------------------------------------------------------------------


def sources_for(
    tmp_path: Path, files: dict[str, bytes], encoding: str = "utf-8"
) -> list[filestore.SearchSource]:
    out = []
    for name, data in files.items():
        path = tmp_path / name.replace("/", "_")
        path.write_bytes(data)
        out.append(filestore.SearchSource(name, path, encoding))
    return out


def search(sources: list[filestore.SearchSource], needle: str, **kw: Any) -> filestore.SearchResult:
    kw.setdefault("max_bytes", 64 * filestore.MIB)
    kw.setdefault("deadline", time.monotonic() + 30)
    kw.setdefault("max_matches", 100)
    kw.setdefault("per_file", 20)
    kw.setdefault("cancel", threading.Event())
    return filestore.search_text(sources, needle, **kw)


def test_an_ascii_phrase_matches_ignoring_case(tmp_path: Path) -> None:
    sources = sources_for(
        tmp_path,
        {
            "a.md": b"Hello World\nnothing here\nthe WORLD and the world again\n",
            "b.md": b"no match\n",
        },
    )
    result = search(sources, "world")
    assert [(m.path, m.line, m.snippet) for m in result.matches] == [
        ("a.md", 1, "Hello World"),
        ("a.md", 3, "the WORLD and the world again"),
    ]
    assert (result.searched, result.files_with_matches, result.stopped) == (2, 1, None)


def test_a_non_ascii_phrase_is_casefolded_and_normalised(tmp_path: Path) -> None:
    sources = sources_for(
        tmp_path,
        {
            "s.md": b"Die STRASSE ist lang\n",
            "nfd.md": f"un cafe{NFD_ACUTE} noir\n".encode(),
        },
    )
    assert [m.line for m in search(sources, "Straße").matches] == [1]
    matches = search(sources, "CAFÉ").matches
    assert [(m.path, m.snippet) for m in matches] == [("nfd.md", "un café noir")]


def test_a_hit_across_a_chunk_boundary_and_a_long_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(filestore, "TEXT_CHUNK_BYTES", 8)
    sources = sources_for(tmp_path, {"a.md": b"first line\nsecond needle line\n"})
    assert [(m.line, m.snippet) for m in search(sources, "NEEDLE").matches] == [
        (2, "second needle line")
    ]
    monkeypatch.setattr(filestore, "SEARCH_LINE_BYTES", 32)
    long = sources_for(tmp_path, {"l.md": b"z" * 300 + b"needle" + b"z" * 300 + b"\nneedle\n"})
    found = search(long, "needle", context=5)
    assert [(m.line, m.snippet) for m in found.matches] == [
        (1, "…zzzzzneedlezzzzz…"),
        (2, "needle"),
    ]


def test_each_budget_stops_the_search_and_says_so(tmp_path: Path) -> None:
    many = b"".join(b"match %d\n" % n for n in range(30))
    sources = sources_for(tmp_path, {"a.md": many, "b.md": many})
    capped = search(sources, "match")
    assert [m.path for m in capped.matches] == ["a.md"] * 20 + ["b.md"] * 20
    assert capped.stopped is None
    assert search(sources, "match", max_matches=5).stopped == "matches"
    assert len(search(sources, "match", max_matches=5).matches) == 5
    assert search(sources, "match", max_bytes=10).stopped == "bytes"
    late = search(sources, "match", deadline=time.monotonic() - 1)
    assert (late.stopped, late.matches) == ("deadline", ())
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(filestore.ReadStopped):
        search(sources, "match", cancel=cancel)
    gone = [filestore.SearchSource("gone.md", tmp_path / "nope", "utf-8"), *sources]
    assert search(gone, "match", per_file=1).unreadable == 1


class CancelAfter(threading.Event):
    """A cancel flag that reads as set from its ``after``-th look on."""

    def __init__(self, after: int) -> None:
        super().__init__()
        self.after = after
        self.looks = 0

    def is_set(self) -> bool:
        self.looks += 1
        return self.looks >= self.after


def test_a_long_carry_before_dense_hits_stays_linear_and_stoppable(tmp_path: Path) -> None:
    # A line near the carry's cap, then many short non-ASCII matching lines:
    # one block, whose hits are counted incrementally and checked one by one.
    data = b"a" * filestore.SEARCH_LINE_BYTES + b"\n" + "é\n".encode() * 21_800
    sources = sources_for(tmp_path, {"crafted.md": data})
    chunks = -(-len(data) // filestore.TEXT_CHUNK_BYTES)
    started = time.monotonic()
    result = search(sources, "é", deadline=started + 2)
    assert time.monotonic() - started < 1.5
    assert [m.line for m in result.matches] == list(range(2, 22))
    started = time.monotonic()
    every = search(sources, "é", per_file=30_000, max_matches=30_000)
    assert time.monotonic() - started < 2
    assert len(every.matches) == 21_800 and every.matches[-1].line == 21_801
    cancel = CancelAfter(chunks + 10)
    with pytest.raises(filestore.ReadStopped):
        search(sources, "é", per_file=20_000, max_matches=20_000, cancel=cancel)
    assert cancel.looks == chunks + 10


# --- read_file and search_files ---------------------------------------------------------


async def test_read_file_frames_the_window_and_says_how_to_go_on(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    notes = await folder(client, project, "notes")
    body = "".join(f"line {n}\n" for n in range(1, 11))
    await upload(client, project, body.encode(), "plan.md", folder_id=notes)
    result = await run(app, conn, project, "read_file", {"path": "notes/plan.md", "limit": 3})
    assert result.ok
    assert result.content == (
        "notes/plan.md, version 1, lines 1-3 of 10. More follows: call read_file with offset 4."
        '\n\n```text name="notes/plan.md"\nline 1\nline 2\nline 3\n```'
    )
    assert result.summary == "Read notes/plan.md, lines 1–3 of 10"
    tail = await run(
        app, conn, project, "read_file", {"path": "NOTES/Plan.Md", "offset": "9", "limit": 5.0}
    )
    assert tail.content.startswith("notes/plan.md, version 1, lines 9-10 of 10.\n")
    assert "More follows" not in tail.content
    clamped = await run(app, conn, project, "read_file", {"path": "notes/plan.md", "limit": 5000})
    assert "(At most 2,000 lines per call.)" in clamped.content
    past = await run(app, conn, project, "read_file", {"path": "notes/plan.md", "offset": 11})
    assert past.content == "Error: notes/plan.md has 10 lines; offset 11 is past the end."
    cut = await run(app, conn, project, "read_file", {"path": "notes/plan.md"}, budget_tokens=200)
    assert "[Cut to fit this conversation" not in cut.content
    await upload(client, project, b"twenty characters!!\n" * 100, "long.md", folder_id=notes)
    small = await run(app, conn, project, "read_file", {"path": "notes/long.md"}, max_chars=900)
    assert small.ok and "[Cut to fit this conversation: lines 1-" in small.content
    assert "to continue.]" in small.content and len(small.content) <= 900
    assert small.content.startswith("notes/long.md, version 1, lines 1-")
    assert "of 100." in small.content.split("\n")[0]
    await upload(client, project, b"", "empty.md")
    empty = await run(app, conn, project, "read_file", {"path": "empty.md"})
    assert (empty.ok, empty.content) == (True, "empty.md, version 1: the file is empty.")


async def test_a_cut_numeric_line_leaves_room_for_its_frame(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    parent = None
    for name in ("d-2024", "10-03", "x_1.2", "y-9.0"):
        parent = await folder(client, project, name, parent)
    await upload(client, project, b"1234567890," * 10_000, "run_1.2.json", folder_id=parent)
    path = "d-2024/10-03/x_1.2/y-9.0/run_1.2.json"
    for budget in (300, 1000, 8192):
        result = await run(
            app, conn, project, "read_file", {"path": path, "limit": 9000}, budget_tokens=budget
        )
        assert result.outcome == "ok", budget
        assert "(At most 2,000 lines per call.)" in result.content
        assert "[Line 1 was cut at" in result.content
        assert tools.result_tokens(result.content) <= budget


async def test_read_file_on_what_isnt_text_answers_in_words(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    await upload(client, project, png_bytes((40, 30)), "photo.png")
    await upload(client, project, simple_pdf(2), "scan.pdf")
    await upload(client, project, OFFICE, "data.xlsx")
    await upload(client, project, b"caf\xe9\n", "latin.txt")
    image = await run(app, conn, project, "read_file", {"path": "photo.png"})
    assert image.ok and image.content == (
        "photo.png is a PNG image (40x30). read_file reads text only. The user can attach it to"
        " a message (paperclip, From project files) so you can see it."
    )
    blind = await run(app, conn, project, "read_file", {"path": "photo.png"}, vision=False)
    assert blind.content.endswith("read_file reads text only. This chat's model can't see images.")
    pdf = await run(app, conn, project, "read_file", {"path": "scan.pdf"})
    assert pdf.content.startswith(
        "scan.pdf is a PDF (page count not known yet). PDF pages are pictures and can't be read"
        " through read_file."
    )
    office = await run(app, conn, project, "read_file", {"path": "data.xlsx"})
    assert office.content == "No reader can open data.xlsx (an Office document)."
    latin = await run(app, conn, project, "read_file", {"path": "latin.txt"})
    assert latin.content == (
        "No reader can open latin.txt (text that isn't UTF-8). The user can save it as UTF-8 to"
        " make it readable."
    )


def test_every_reader_note_has_words_for_the_model() -> None:
    assert set(tools.TOOL_READER_NOTES) == set(filestore.READER_NOTES)


async def test_errors_are_results_the_model_reads(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    notes = await folder(client, project, "notes")
    await upload(client, project, b"plan\n", "plan.md", folder_id=notes)
    ctx = context(app, conn, project)
    cases: list[tuple[StepCall, str, str]] = [
        (
            call("zq_tool", {}),
            (
                "Error: there is no tool named zq_tool; the tools are list_files, read_file and"
                " search_files."
            ),
            "Couldn't run zq_tool: no such tool",
        ),
        (
            call("read_file", raw='{"path": "notes/pl'),
            (
                "Error: the arguments for read_file weren't a JSON object. Send them as an object,"
                ' like {"path": "notes/plan.md"}.'
            ),
            "Couldn't run read_file: the arguments weren't valid",
        ),
        (
            call("read_file", {"file": "notes/plan.md"}),
            "Error: read_file has no argument named file; its arguments are path, offset, limit.",
            (
                "Couldn't run read_file: read_file has no argument named file; its arguments are"
                " path, offset, limit"
            ),
        ),
        (
            call("read_file", {}),
            "Error: read_file needs path, the file's path in the project, like notes/plan.md.",
            (
                "Couldn't run read_file: read_file needs path, the file's path in the project, like"
                " notes/plan.md"
            ),
        ),
        (
            call("read_file", {"path": "notes/plan.md", "offset": "one"}),
            "Error: offset must be a whole number.",
            "Couldn't run read_file: offset must be a whole number",
        ),
        (
            call("read_file", {"path": "notes/b.md"}),
            (
                "Error: No b.md in notes/ (the folder exists). Call list_files with path notes/ to"
                " see what is there."
            ),
            "Couldn't read notes/b.md: not found",
        ),
        (
            call("read_file", {"path": "notes"}),
            "Error: notes/ is a folder; use list_files with path notes/.",
            "Couldn't read notes/: a folder",
        ),
        (
            call("read_file", {"path": "../x"}),
            "Error: paths start at the project root and can't go up with ..",
            "Couldn't read ../x: not a usable path",
        ),
        (
            call("search_files", {"query": "   "}),
            "Error: query must be 1 to 200 characters of text.",
            "Couldn't search: the query wasn't usable",
        ),
    ]
    for offset in ("²", "+-3", "1" * 5000):
        cases.append(
            (
                call("read_file", {"path": "notes/plan.md", "offset": offset}),
                "Error: offset must be a whole number.",
                "Couldn't run read_file: offset must be a whole number",
            )
        )
    for step_call, content, summary in cases:
        result = await tools.run_call(ctx, step_call)
        assert (result.ok, result.content, result.summary) == (False, content, summary)
    for path in ("///", "////"):
        listed = await tools.run_call(ctx, call("list_files", {"path": path}))
        assert listed.ok and listed.content.startswith("Project files ("), path
        searched = await tools.run_call(ctx, call("search_files", {"query": "x", "path": path}))
        assert searched.ok and searched.outcome == "ok", path
    rooted = await tools.run_call(ctx, call("read_file", {"path": "///"}))
    assert rooted.content == (
        "Error: read_file needs a file's path, like notes/plan.md. Call list_files to see the"
        " files."
    )
    oversize = StepCall(0, "c", "read_file", "{}", "{...", None, True)
    result = await tools.run_call(ctx, oversize)
    assert result.content == "Error: the arguments for read_file were too long."
    assert tools.no_room_result().content == tools.NO_ROOM_TEXT
    assert not tools.not_run_result().ok
    # A hostile name is cleaned and clipped in the chip.
    hostile = call("zq" + chr(0x202E) + "x" * 300 + chr(0x7), {})
    result = await tools.run_call(ctx, hostile)
    assert chr(0x202E) not in result.summary and chr(7) not in result.summary
    assert len(result.summary) < 170


async def test_markers_ride_after_the_result_within_its_budget(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    await upload(client, project, b"plan\n", "plan.md")
    result = await run(
        app,
        conn,
        project,
        "read_file",
        {"path": "plan.md"},
        markers=(tools.LAST_STEP_MARKER, tools.REPEAT_MARKER),
    )
    assert result.content.endswith(f"\n```\n\n{tools.LAST_STEP_MARKER}\n{tools.REPEAT_MARKER}")
    error = await run(app, conn, project, "read_file", {"path": "x.md"}, markers=("[m]",))
    assert error.content.endswith("\n\n[m]") and not error.ok
    starved = await run(app, conn, project, "read_file", {"path": "plan.md"}, budget_tokens=20)
    assert starved.content == tools.NO_ROOM_TEXT


async def test_search_files_finds_its_blobs_on_the_worker_thread(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await new_project(client)
    for n in range(3):
        await upload(client, project, b"the budget\n", f"n{n}.md")
    loop_thread = threading.get_ident()
    threads: list[int] = []
    real = filestore.blob_path

    def watched(data_dir: Path, blob_id: str) -> Path:
        threads.append(threading.get_ident())
        return real(data_dir, blob_id)

    monkeypatch.setattr(filestore, "blob_path", watched)
    result = await run(app, conn, project, "search_files", {"query": "budget"})
    assert result.summary == 'Searched for "budget": 3 lines in 3 files'
    assert len(threads) == 3 and loop_thread not in threads


async def test_search_files_frames_matches_and_what_it_skipped(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    notes = await folder(client, project, "notes")
    await upload(
        client, project, b"a budget line\nnothing\nBUDGET again\n", "a.md", folder_id=notes
    )
    await upload(client, project, b"the budget\n", "b.md")
    await upload(client, project, png_bytes(), "p.png", folder_id=notes)
    result = await run(app, conn, project, "search_files", {"query": "budget"})
    assert result.ok
    assert result.content == (
        'Search for "budget" (literal, ignoring case) in the project: 3 matching lines in 2'
        ' files.\n\n```text name="search results"\nnotes/a.md:1: a budget line\n'
        "notes/a.md:3: BUDGET again\nb.md:1: the budget\n```\n\n"
        "[1 file was not searched: images, PDFs or files without a text reader.]"
    )
    assert result.summary == 'Searched for "budget": 3 lines in 2 files'
    scoped = await run(app, conn, project, "search_files", {"query": "budget", "path": "notes/"})
    assert "in notes/: 2 matching lines in 1 file." in scoped.content
    one = await run(app, conn, project, "search_files", {"query": "budget", "path": "b.md"})
    assert "in b.md: 1 matching line in 1 file." in one.content
    none = await run(app, conn, project, "search_files", {"query": "zzz"})
    assert none.ok and none.content.startswith(
        'Search for "zzz" (literal, ignoring case) in the project: no matches.'
    )
    assert none.summary == 'Searched for "zzz": no matches'


# --- execution ---------------------------------------------------------------------------


async def test_an_unexpected_failure_is_an_internal_result_logged_by_type(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    project = await new_project(client)

    async def boom(*_: Any, **__: Any) -> None:
        raise KeyError("zq7-marker-dir/zq7-secret.md")

    monkeypatch.setattr(filestore, "project_tree", boom)
    with caplog.at_level(logging.DEBUG):
        result = await run(app, conn, project, "list_files", {"path": ""})
    assert (result.ok, result.content, result.outcome) == (
        False,
        tools.INTERNAL_TEXT,
        "error:internal",
    )
    messages = " ".join(record.getMessage() for record in caplog.records)
    assert "KeyError" in messages and "list_files" in messages
    assert "zq7" not in messages and not any(record.exc_text for record in caplog.records)


async def test_the_deadline_starts_when_a_worker_picks_the_call_up(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await new_project(client)
    await upload(client, project, b"plan\n" * 10, "plan.md")
    monkeypatch.setattr(tools, "READ_DEADLINE_S", 0.3)
    release = threading.Event()
    busy = [gates.TOOL_POOL.submit(release.wait, 5) for _ in range(gates.TOOL_CONCURRENCY)]
    task = asyncio.create_task(run(app, conn, project, "read_file", {"path": "plan.md"}))
    await asyncio.sleep(0.6)
    release.set()
    result = await asyncio.wait_for(task, 5)
    assert result.ok, result.content
    for future in busy:
        future.result(timeout=5)


async def test_a_cancelled_call_stops_its_pool_thread(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await new_project(client)
    await upload(client, project, b"text\n", "slow.md")
    monkeypatch.setattr(tools, "SEARCH_DEADLINE_S", 30.0)
    started, finished = threading.Event(), threading.Event()

    def endless(path: Path, encoding: str, project_id: Any = None) -> Iterator[bytes]:
        started.set()
        while True:
            time.sleep(0.01)
            yield b"no match here\n"

    real = filestore.search_text

    def watched(*args: Any, **kwargs: Any) -> Any:
        try:
            return real(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(filestore, "iter_utf8", endless)
    monkeypatch.setattr(filestore, "search_text", watched)
    task = asyncio.create_task(run(app, conn, project, "search_files", {"query": "zq"}))
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The thread itself stops at its next chunk, long before the deadline.
    assert await asyncio.to_thread(finished.wait, 2)


# --- the definitions ------------------------------------------------------------------------


def _sorted_everywhere(value: Any) -> bool:
    if isinstance(value, dict):
        return list(value) == sorted(value) and all(_sorted_everywhere(v) for v in value.values())
    if isinstance(value, list):
        return all(_sorted_everywhere(item) for item in value)
    return True


def test_the_definitions_are_sorted_ascii_and_as_designed() -> None:
    for hint in (False, True):
        array = tools.definitions(hint=hint)
        text = json.dumps(array)
        assert text == json.dumps(array, sort_keys=True)
        assert _sorted_everywhere(array)
        assert text.isascii() and not set("<>&") & set(text)
    array = tools.definitions()
    assert [d["function"]["name"] for d in array] == ["list_files", "read_file", "search_files"]
    assert [d["function"]["parameters"].get("required") for d in array] == [
        None,
        ["path"],
        ["query"],
    ]
    assert all(d["function"]["parameters"]["additionalProperties"] is False for d in array)
    assert array[0]["function"]["description"].startswith("List the files and folders")
    assert tools.LIST_FILES_HINT not in json.dumps(array)
    hinted = tools.definitions(hint=True)
    assert hinted[0]["function"]["description"].startswith(tools.LIST_FILES_HINT + " List the")
    assert hinted[1:] == array[1:]


def test_offered_stamp_and_estimate() -> None:
    project_chat = {"project_id": "p"}
    # Without the endpoint's usage: the reads alone.
    assert tools.offered(project_chat, {"tools": 1}, usage=False) == tools.definitions()
    assert tools.offered(project_chat, {"tools": 0}, usage=True) is None
    assert tools.offered(project_chat, None, usage=True) is None
    assert tools.offered({"project_id": None}, {"tools": 1}, usage=True) is None
    # A row without the column.
    assert tools.offered(project_chat, {"vision": 1}, usage=True) is None
    array = tools.definitions()
    assert tools.tools_hash(array) == tools.tools_hash(tools.definitions())
    assert tools.tools_hash(array) != tools.tools_hash(tools.definitions(hint=True))
    assert tools.tools_hash(None) is None and tools.tools_hash([]) is None
    assert tools.est_tools_tokens(array) == len(json.dumps(array, sort_keys=True)) // 4
    assert tools.reckoned_tokens(array) == tools.est_tools_tokens(array) + 512
    assert tools.reckoned_tokens(None) == 0


# --- a read writes nothing ---------------------------------------------------------------


async def test_tool_reads_write_nothing_and_leave_a_delete_free(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    data_dir = app.state.settings.data_dir
    project = await new_project(client)
    text = await upload(client, project, b"a budget line\n", "plan.md")
    await upload(client, project, png_bytes(), "photo.png")
    await upload(client, project, simple_pdf(2), "scan.pdf")
    before = await query(app, "SELECT updated_at FROM projects WHERE id = ?", project)
    cache_before = sorted(str(p) for p in (data_dir / "cache").rglob("*"))
    denied: list[tuple[Any, ...]] = []
    reads = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}

    def authorizer(action: int, *args: Any) -> int:
        if action in reads:
            return sqlite3.SQLITE_OK
        denied.append((action, *args))
        return sqlite3.SQLITE_DENY

    await conn.set_authorizer(authorizer)
    results = [
        await run(app, conn, project, "list_files"),
        await run(app, conn, project, "read_file", {"path": "plan.md"}),
        await run(app, conn, project, "read_file", {"path": "photo.png"}),
        await run(app, conn, project, "read_file", {"path": "scan.pdf"}),
        await run(app, conn, project, "search_files", {"query": "budget"}),
    ]
    await conn.set_authorizer(None)
    assert all(result.ok for result in results), [r.content for r in results]
    assert denied == []
    assert await query(app, "SELECT COUNT(*) FROM attachments") == [(0,)]
    assert await query(app, "SELECT pdf_pages FROM project_file_versions WHERE reader = 'pdf'") == [
        (None,)
    ]
    assert await query(app, "SELECT updated_at FROM projects WHERE id = ?", project) == before
    assert sorted(str(p) for p in (data_dir / "cache").rglob("*")) == cache_before
    # Nothing holds the version: the file's delete frees its blob.
    ((blob,),) = await query(
        app, "SELECT blob_id FROM project_file_versions WHERE entry_id = ?", text["id"]
    )
    response = await client.delete(
        f"/api/projects/{project}/entries/{text['id']}",
        headers=as_user("alice") | {"Content-Type": "application/json"},
    )
    assert response.status_code == 204
    assert not filestore.blob_path(data_dir, blob).exists()
    assert await query(app, "SELECT COUNT(*) FROM file_blobs WHERE id = ?", blob) == [(0,)]


async def test_read_file_never_holds_a_big_file(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    entry = await upload(client, project, b"small\n", "big.log")
    ((blob,),) = await query(
        app, "SELECT blob_id FROM project_file_versions WHERE id = ?", entry["latest"]["id"]
    )
    # The stored bytes grown in place to 100 MB: only the reader sees them.
    with filestore.blob_path(app.state.settings.data_dir, blob).open("wb") as handle:
        line = b"z" * 99 + b"\n"
        for _ in range(100):
            handle.write(line * 10_000)
    tracemalloc.start()
    try:
        result = await run(
            app, conn, project, "read_file", {"path": "big.log", "offset": 999_998, "limit": 5}
        )
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert result.ok, result.content
    assert "lines 999,998-1,000,000 of 1,000,000." in result.content
    assert peak < 8 * 1024 * 1024, peak
