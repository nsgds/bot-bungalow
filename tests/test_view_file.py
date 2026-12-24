"""view_file, the runner's side: offered only with the picture setting (and
the tools list otherwise unchanged), list_files and read_file pointing at
it, the pages argument, the pictures of an image or of the pages asked for
— rendered alone, never from page 1, never claiming a partial set complete
— the call, step, reply, window and byte limits with what the text says
about each, failures as results, and a runner that writes no row."""

import json
import sqlite3
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import png_bytes
from fastapi import FastAPI
from pdf_fixtures import encrypted_pdf, simple_pdf
from test_files_upload import new_project, query
from test_tools_files import OFFICE, _sorted_everywhere, call, upload

from bungalow import copies, filestore, pdf, tools
from bungalow.db import connect, db_path


@pytest.fixture
async def conn(app: FastAPI) -> AsyncIterator[aiosqlite.Connection]:
    connection = await connect(db_path(app.state.settings.data_dir))
    try:
        yield connection
    finally:
        await connection.close()


def room(**overrides: int) -> tools.PictureRoom:
    values = {
        "tokens": 100_000,
        "per_picture": 1024,
        "step_left": tools.STEP_PICTURES_MAX,
        "reply_left": tools.REPLY_PICTURES_MAX,
        "bytes": 1 << 40,
    }
    values.update(overrides)
    return tools.PictureRoom(**values)


def context(
    app: FastAPI, conn: aiosqlite.Connection, project_id: str, *, pictures: bool = True
) -> tools.ToolContext:
    return tools.ToolContext(
        conn,
        app.state.settings.data_dir,
        project_id,
        "alice",
        True,
        pictures=pictures,
        app=app,
        max_image_dim=app.state.settings.max_image_dim,
    )


async def view(
    app: FastAPI,
    conn: aiosqlite.Connection,
    project_id: str,
    arguments: Any,
    *,
    pictures: tools.PictureRoom | None = None,
    **kwargs: Any,
) -> tools.ToolResult:
    return await tools.run_call(
        context(app, conn, project_id),
        call("view_file", arguments),
        pictures=pictures if pictures is not None else room(),
        **kwargs,
    )


def spawns_of(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The worker's command lines, the real worker still running."""
    seen: list[list[str]] = []
    real = pdf.worker_argv

    def spy(*args: Any) -> list[str]:
        argv = real(*args)
        seen.append(argv[6:])
        return argv

    monkeypatch.setattr(pdf, "worker_argv", spy)
    return seen


STAND_IN = r"""
import json, sys
from pathlib import Path
out, total, size = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
listed = [int(n) for n in sys.argv[4].split(",")]
written = [n for n in listed if n <= total]
for n in written:
    (out / f"page-{n:04d}.png").write_bytes(b"P" * (size + n))
print(json.dumps({"pages": written, "total": total}))
"""


def stand_in(monkeypatch: pytest.MonkeyPatch, total: int, size: int = 1000) -> list[str]:
    """A pages-mode worker for a ``total``-page file whose page N is
    ``size + N`` bytes; returns the page lists it was asked for."""
    asked: list[str] = []

    def argv(
        source: Path, out_dir: Path, max_dim: int, max_pages: int, mode: str = "strict", *rest: Any
    ) -> list[str]:
        assert mode == "pages"
        listed = ",".join(str(n) for n in rest[1])
        asked.append(listed)
        return [sys.executable, "-c", STAND_IN, str(out_dir), str(total), str(size), listed]

    monkeypatch.setattr(pdf, "worker_argv", argv)
    return asked


# --- offering ----------------------------------------------------------------------------


def test_view_file_joins_the_definitions_only_with_pictures() -> None:
    plain = tools.definitions()
    with_pictures = tools.definitions(pictures=True)
    for array in (with_pictures, tools.definitions(pictures=True, hint=True)):
        text = json.dumps(array)
        assert text == json.dumps(array, sort_keys=True) and _sorted_everywhere(array)
        assert text.isascii() and not set("<>&") & set(text)
    assert [d["function"]["name"] for d in with_pictures] == [
        "list_files",
        "read_file",
        "search_files",
        "view_file",
    ]
    view_def = with_pictures[3]["function"]
    assert view_def["parameters"]["required"] == ["path"]
    assert sorted(view_def["parameters"]["properties"]) == ["pages", "path"]
    assert view_def["parameters"]["additionalProperties"] is False
    assert "view_file" in with_pictures[0]["function"]["description"]
    assert "view_file shows them" in with_pictures[1]["function"]["description"]
    assert with_pictures[2] == plain[2]
    # A chat not cleared for pictures keeps its tools list byte for byte.
    assert "view_file" not in json.dumps(plain)
    project = {"project_id": "p"}
    both = {"tools": 1, "tool_pictures": 1, "vision": 1}
    assert tools.offered(project, both, usage=False) == with_pictures
    assert tools.pictures_offered(project, both)
    for row in (
        {"tools": 1, "tool_pictures": 0, "vision": 1},
        {"tools": 1, "tool_pictures": 1, "vision": 0},
        {"tools": 1},
    ):
        assert tools.offered(project, row, usage=False) == plain
        assert not tools.pictures_offered(project, row)
    assert tools.offered(project, {"tools": 0, "tool_pictures": 1, "vision": 1}, usage=True) is None
    assert tools.offered({"project_id": None}, both, usage=True) is None
    assert not tools.pictures_offered({"project_id": None}, both)
    assert tools.tools_hash(with_pictures) != tools.tools_hash(plain)


async def test_list_files_and_read_file_point_at_view_file(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    await upload(client, project, png_bytes((40, 30)), "photo.png")
    await upload(client, project, simple_pdf(2), "scan.pdf")
    ctx = context(app, conn, project)
    listing = await tools.run_call(ctx, call("list_files"))
    assert "photo.png (PNG image, 40x30: view_file shows it)" in listing.content
    assert (
        "scan.pdf (PDF, page count not known yet: view_file shows it, a few pages at a time)"
        in listing.content
    )
    image = await tools.run_call(ctx, call("read_file", {"path": "photo.png"}))
    assert image.ok and image.content == (
        "photo.png is a PNG image (40x30). read_file reads text only. Call view_file with this"
        " path to see it."
    )
    document = await tools.run_call(ctx, call("read_file", {"path": "scan.pdf"}))
    assert document.content.endswith("Call view_file with this path to see its pages.")
    # Without pictures offered, the wording is the text tools' as before.
    blind = context(app, conn, project, pictures=False)
    assert "view_file" not in (await tools.run_call(blind, call("list_files"))).content
    before = await tools.run_call(blind, call("read_file", {"path": "photo.png"}))
    assert "paperclip" in before.content and "view_file" not in before.content
    unknown = await tools.run_call(blind, call("view_file", {"path": "photo.png"}))
    assert unknown.outcome == "error:unknown_tool"
    assert unknown.content == (
        "Error: there is no tool named view_file; the tools are list_files, read_file and"
        " search_files."
    )
    offered = await tools.run_call(ctx, call("zq_tool", {}))
    assert offered.content.endswith(
        "the tools are list_files, read_file, search_files and view_file."
    )


def test_pages_are_parsed_leniently_and_never_expanded() -> None:
    assert tools.parse_pages("5-8") == [(5, 8)]
    assert tools.parse_pages("3") == [(3, 3)]
    assert tools.parse_pages("1,4,9") == [(1, 1), (4, 4), (9, 9)]
    assert tools.parse_pages(" 1 - 3 , 7 ") == [(1, 3), (7, 7)]
    assert tools.parse_pages("5–8") == [(5, 8)]
    for bad in ("", "0", "8-5", "a", "1-", "-3", "1,,2", "1.5", "5-8-9", "1" * 12, "x" * 201):
        assert tools.parse_pages(bad) is None, bad
    assert tools.first_pages([(1, 4)], 8) == ([1, 2, 3, 4], False)
    assert tools.first_pages([(1, 10**9)], 8) == ([1, 2, 3, 4, 5, 6, 7, 8], True)
    assert tools.first_pages([(9, 9), (1, 1), (4, 4)], 8) == ([1, 4, 9], False)
    assert tools.first_pages([(3, 5), (1, 4)], 8) == ([1, 2, 3, 4, 5], False)
    assert tools.first_pages([(1, 8), (20, 20)], 8) == ([1, 2, 3, 4, 5, 6, 7, 8], True)
    assert tools.first_pages([(1, 8), (2, 3)], 8) == ([1, 2, 3, 4, 5, 6, 7, 8], False)
    assert tools.page_runs([5, 6, 7, 8]) == "5–8"
    assert tools.page_runs([1, 4, 9]) == "1, 4, 9"
    assert tools.page_runs([1, 2, 3, 7], "-", ",") == "1-3,7"
    assert tools.pages_phrase([3]) == "page 3"
    assert tools.pages_phrase([5, 6]) == "pages 5–6"


# --- what isn't a picture ---------------------------------------------------------------------


async def test_what_view_file_cannot_show_is_an_error_it_reads(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    await upload(client, project, b"plan\n", "plan.md")
    await upload(client, project, OFFICE, "data.xlsx")
    await upload(client, project, png_bytes((8, 8)), "photo.png")
    text = await view(app, conn, project, {"path": "plan.md"})
    assert (text.ok, text.outcome) == (False, "error:not_a_picture")
    assert text.content == "Error: plan.md is a text file; use read_file to read it."
    assert text.summary == "Couldn't view plan.md: text"
    stored = await view(app, conn, project, {"path": "data.xlsx"})
    assert stored.content == "Error: No reader can open data.xlsx (an Office document)."
    missing = await view(app, conn, project, {"path": "nope.pdf"})
    assert missing.outcome == "error:not_found"
    assert missing.summary == "Couldn't view nope.pdf: not found"
    for bad in ("1-", "z", "9-2"):
        result = await view(app, conn, project, {"path": "photo.png", "pages": bad})
        assert result.content == 'Error: pages must be page numbers, like "5-8", "3" or "1,4,9".'
    paged = await view(app, conn, project, {"path": "photo.png", "pages": "2"})
    assert paged.content == "Error: photo.png is an image, one picture; leave pages out."
    listed = await view(app, conn, project, {"path": "photo.png", "pages": ["1"]})
    assert listed.outcome == "error:bad_arguments"
    assert await query(app, "SELECT COUNT(*) FROM attachments") == [(0,)]


# --- an image ------------------------------------------------------------------------------


async def test_an_image_is_one_picture_from_its_attachment_copy(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    data_dir = app.state.settings.data_dir
    project = await new_project(client)
    entry = await upload(client, project, png_bytes((3000, 1500)), "photo.png")
    ((blob, version),) = await query(
        app, "SELECT blob_id, id FROM project_file_versions WHERE entry_id = ?", entry["id"]
    )
    result = await view(app, conn, project, {"path": "photo.png"})
    assert result.ok, result.content
    assert result.content == "photo.png, version 1, a PNG image, 3000x1500: 1 picture follows."
    assert result.summary == "Viewed photo.png"
    copy = copies.image_file(data_dir, blob, 2048)
    assert copy is not None
    shown = result.shown
    assert shown is not None
    assert (shown.version_id, shown.blob_id, shown.label, shown.reader, shown.dim) == (
        version,
        blob,
        "photo.png",
        "image",
        2048,
    )
    assert shown.pages == (tools.ShownPage(None, "image/png", copy.stat().st_size, ".png"),)
    # Numbered "1" is the image itself; past the byte room it isn't shown.
    again = await view(app, conn, project, {"path": "photo.png", "pages": "1"})
    assert again.shown == shown
    over = await view(app, conn, project, {"path": "photo.png"}, pictures=room(bytes=10))
    assert (over.content, over.exhausted, over.shown) == (
        tools.PICTURES_EXHAUSTED_TEXT,
        tools.BYTE_ROOM,
        None,
    )
    tight = await view(app, conn, project, {"path": "photo.png"}, pictures=room(tokens=1000))
    assert tight.content == tools.NO_ROOM_TEXT
    # The reply's last picture: said so.
    last = await view(app, conn, project, {"path": "photo.png"}, pictures=room(reply_left=1))
    assert last.content == (
        "photo.png, version 1, a PNG image, 3000x1500: 1 picture follows.\n"
        + tools.REPLY_FULL_NOTE
    )
    assert last.exhausted == tools.REPLY_LIMIT and last.shown == shown


# --- PDF pages ------------------------------------------------------------------------------


async def test_only_the_pages_asked_for_render_and_the_set_claims_nothing(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = app.state.settings.data_dir
    project = await new_project(client)
    entry = await upload(client, project, simple_pdf(12), "report.pdf")
    ((blob,),) = await query(
        app, "SELECT blob_id FROM project_file_versions WHERE entry_id = ?", entry["id"]
    )
    seen = spawns_of(monkeypatch)
    result = await view(app, conn, project, {"path": "report.pdf", "pages": "5-8"})
    assert result.ok, result.content
    assert seen == [["4", "pages", "5,6,7,8"]]
    assert result.content == (
        "report.pdf, version 1, pages 5–8 of 12: 4 pictures follow, in order. Call view_file"
        ' with pages "9-12" to continue.'
    )
    assert result.summary == "Viewed report.pdf, pages 5–8 of 12"
    shown = result.shown
    assert shown is not None and shown.total == 12 and shown.reader == "pdf"
    assert [page.number for page in shown.pages] == [5, 6, 7, 8]
    directory = copies.set_dir(data_dir, blob, 2048)
    assert sorted(p.name for p in directory.iterdir()) == [
        "page-0005.png",
        "page-0006.png",
        "page-0007.png",
        "page-0008.png",
    ]
    assert copies.set_meta(data_dir, blob, 2048) is None
    assert not copies.complete_set(data_dir, blob, 2048, 12)
    assert [page.size for page in shown.pages] == [
        (directory / f"page-{n:04d}.png").stat().st_size for n in (5, 6, 7, 8)
    ]
    # Pages already there render nothing again; only the missing one does.
    seen.clear()
    overlap = await view(app, conn, project, {"path": "report.pdf", "pages": "8-9"})
    assert seen == [["1", "pages", "9"]]
    assert overlap.content.startswith("report.pdf, version 1, pages 8–9 of 12:")


async def test_the_default_is_the_first_four_and_a_call_shows_at_most_eight(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await new_project(client)
    await upload(client, project, simple_pdf(3), "short.pdf")
    await upload(client, project, simple_pdf(4), "long.pdf")
    stand_in(monkeypatch, 30)
    first = await view(app, conn, project, {"path": "long.pdf"})
    assert first.content == (
        "long.pdf, version 1, pages 1–4 of 30: 4 pictures follow, in order. Call view_file with"
        ' pages "5-8" to continue.'
    )
    wide = await view(app, conn, project, {"path": "long.pdf", "pages": "10-100000"})
    assert wide.content == (
        "long.pdf, version 1, pages 10–17 of 30: 8 pictures follow, in order. (At most 8 pages"
        ' per call.) Call view_file with pages "18-21" to continue.'
    )
    listed = await view(app, conn, project, {"path": "long.pdf", "pages": "9,1,4"})
    assert listed.content.startswith("long.pdf, version 1, pages 1, 4, 9 of 30: 3 pictures")
    stand_in(monkeypatch, 3)
    short = await view(app, conn, project, {"path": "short.pdf"})
    assert short.content == "short.pdf, version 1, pages 1–3 of 3: 3 pictures follow, in order."


async def test_pages_past_the_end(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await new_project(client)
    await upload(client, project, simple_pdf(3), "d.pdf")
    stand_in(monkeypatch, 6)
    # Not known yet: the render finds the end.
    some = await view(app, conn, project, {"path": "d.pdf", "pages": "5-8"})
    assert some.content == (
        "d.pdf, version 1, pages 5–6 of 6: 2 pictures follow, in order.\n"
        "[Pages 7–8: past the end of the file.]"
    )
    # Known now: refused before anything renders.
    await conn.execute("UPDATE project_file_versions SET pdf_pages = 6")
    await conn.commit()
    none = await view(app, conn, project, {"path": "d.pdf", "pages": "9"})
    assert none.outcome == "error:past_end"
    assert none.content == "Error: d.pdf has 6 pages; page 9 is past the end."


async def test_fewer_pages_when_fewer_fit_and_how_to_see_the_rest(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await new_project(client)
    await upload(client, project, simple_pdf(3), "d.pdf")
    asked = stand_in(monkeypatch, 20)
    two = await view(
        app, conn, project, {"path": "d.pdf", "pages": "3-6"}, pictures=room(tokens=2 * 1024 + 90)
    )
    assert two.content == (
        "d.pdf, version 1, pages 3–4 of 20: 2 pictures follow, in order.\n"
        '[Only pages 3–4 fit this conversation. Call view_file with pages "5-6" to see the rest.]'
    )
    # Reserved before the render: the pages that don't fit never render.
    assert asked == ["3,4"]
    costly = await view(
        app, conn, project, {"path": "d.pdf"}, pictures=room(tokens=4 * 3700, per_picture=3700)
    )
    assert costly.shown is not None and len(costly.shown.pages) == 3
    none = await view(app, conn, project, {"path": "d.pdf"}, pictures=room(tokens=1000))
    assert none.content == tools.NO_ROOM_TEXT and none.shown is None


async def test_the_step_and_reply_caps(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await new_project(client)
    await upload(client, project, simple_pdf(3), "d.pdf")
    stand_in(monkeypatch, 20)
    step = await view(
        app, conn, project, {"path": "d.pdf", "pages": "1-4"}, pictures=room(step_left=3)
    )
    assert step.content.endswith(
        "[Page 4 not shown: at most 16 pictures are shown in one step. Call view_file with pages"
        ' "4" in the next step.]'
    )
    assert step.exhausted is None
    reply = await view(
        app, conn, project, {"path": "d.pdf", "pages": "1-4"}, pictures=room(reply_left=1)
    )
    assert reply.content.endswith(
        "[Pages 2–4 not shown: this reply has shown 32 pictures, the most one reply may.]"
    )
    assert reply.exhausted == tools.REPLY_LIMIT
    assert reply.shown is not None and len(reply.shown.pages) == 1
    # A tie between the two caps is the reply's: no "next step" to call in.
    tie = await view(
        app,
        conn,
        project,
        {"path": "d.pdf", "pages": "1-4"},
        pictures=room(step_left=3, reply_left=3),
    )
    assert tie.content.endswith(
        "[Page 4 not shown: this reply has shown 32 pictures, the most one reply may.]"
    )
    assert "next step" not in tie.content and tie.exhausted == tools.REPLY_LIMIT
    # Filled exactly: said so, and no call offered to continue.
    filled = await view(
        app, conn, project, {"path": "d.pdf", "pages": "1-4"}, pictures=room(reply_left=4)
    )
    assert filled.content == (
        "d.pdf, version 1, pages 1–4 of 20: 4 pictures follow, in order.\n"
        + tools.REPLY_FULL_NOTE
    )
    assert filled.exhausted == tools.REPLY_LIMIT
    done = await view(app, conn, project, {"path": "d.pdf"}, pictures=room(reply_left=0))
    assert (done.content, done.exhausted) == (tools.REPLY_PICTURES_TEXT, tools.REPLY_LIMIT)
    assert done.summary == "Not shown: this reply's pictures are used up"
    full = await view(app, conn, project, {"path": "d.pdf"}, pictures=room(step_left=0))
    assert (full.content, full.exhausted) == (tools.STEP_PICTURES_TEXT, None)


async def test_the_byte_room_shows_what_fits_and_then_is_used_up(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await new_project(client)
    await upload(client, project, simple_pdf(3), "d.pdf")
    stand_in(monkeypatch, 20, size=1000)
    # Pages 1 and 2 are 1001 and 1002 bytes: room for the first alone.
    one = await view(
        app, conn, project, {"path": "d.pdf", "pages": "1-2"}, pictures=room(bytes=2002)
    )
    assert one.content == (
        "d.pdf, version 1, page 1 of 20: 1 picture follows.\n"
        "[Page 2 not shown: this conversation's pictures have reached what one send can carry.]"
    )
    assert one.exhausted == tools.BYTE_ROOM
    assert one.shown is not None and one.shown.bytes == 1001
    none = await view(app, conn, project, {"path": "d.pdf"}, pictures=room(bytes=1000))
    assert (none.content, none.exhausted, none.shown) == (
        tools.PICTURES_EXHAUSTED_TEXT,
        tools.BYTE_ROOM,
        None,
    )
    assert none.summary == "Not shown: no room for more pictures"
    zero = await view(app, conn, project, {"path": "d.pdf"}, pictures=room(bytes=0))
    assert zero.content == tools.PICTURES_EXHAUSTED_TEXT


async def test_failures_are_results_the_model_reads(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await new_project(client)
    await upload(client, project, encrypted_pdf(), "locked.pdf")
    await upload(client, project, simple_pdf(2), "d.pdf")
    locked = await view(app, conn, project, {"path": "locked.pdf"})
    # The upload may already have settled it as stored only; either way it is refused.
    assert not locked.ok and locked.shown is None
    monkeypatch.setattr(pdf, "worker_argv", lambda *a: ["sh", "-c", "exit 3"])
    broken = await view(app, conn, project, {"path": "d.pdf"})
    assert broken.outcome == "error:render"
    assert broken.content == (
        "Error: d.pdf's pages couldn't be made into pictures in time. Try fewer pages."
    )
    monkeypatch.setattr(pdf, "worker_argv", lambda *a: ["sleep", "30"])
    monkeypatch.setattr(pdf, "RENDER_TIMEOUT_S", 0.2)
    slow = await view(app, conn, project, {"path": "d.pdf"})
    assert slow.outcome == "error:render"


async def test_an_encrypted_pdf_render_says_so(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
) -> None:
    project = await new_project(client)
    entry = await upload(client, project, encrypted_pdf(), "locked.pdf")
    await conn.execute(
        "UPDATE project_file_versions SET reader = 'pdf', reader_note = NULL WHERE entry_id = ?",
        (entry["id"],),
    )
    await conn.commit()
    result = await view(app, conn, project, {"path": "locked.pdf"})
    assert result.outcome == "error:unreadable"
    assert result.content == "Error: locked.pdf couldn't be shown (an encrypted PDF)."


async def test_the_runner_writes_no_row(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    project = await new_project(client)
    await upload(client, project, simple_pdf(2), "d.pdf")
    await upload(client, project, png_bytes((8, 8)), "p.png")
    denied: list[tuple[Any, ...]] = []
    reads = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}

    def authorizer(action: int, *args: Any) -> int:
        if action in reads:
            return sqlite3.SQLITE_OK
        denied.append((action, *args))
        return sqlite3.SQLITE_DENY

    await conn.set_authorizer(authorizer)
    results = [
        await view(app, conn, project, {"path": "d.pdf"}),
        await view(app, conn, project, {"path": "p.png"}),
    ]
    await conn.set_authorizer(None)
    assert all(result.ok and result.shown is not None for result in results)
    assert denied == []
    assert await query(app, "SELECT COUNT(*) FROM attachments") == [(0,)]
    assert await query(app, "SELECT pdf_pages FROM project_file_versions WHERE reader = 'pdf'") == [
        (None,)
    ]


async def test_a_low_disk_makes_no_picture(
    app: FastAPI,
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await new_project(client)
    await upload(client, project, simple_pdf(2), "d.pdf")
    monkeypatch.setattr(filestore, "disk_ok", lambda *a, **k: False)
    result = await view(app, conn, project, {"path": "d.pdf"})
    assert result.outcome == "error:low_disk"
    assert result.content == "Error: d.pdf can't be shown now: the server is low on disk space."


# --- the worker's pages mode -------------------------------------------------------------


async def test_the_worker_renders_these_pages_only(tmp_path: Path) -> None:
    source = tmp_path / "in.pdf"
    source.write_bytes(simple_pdf(5))
    out = tmp_path / "out"
    out.mkdir()
    written, total = await pdf.render_file_pages(
        source, out, max_dim=64, numbers=[4, 2, 9], cpu_s=20, wall_s=40
    )
    assert (written, total) == ([2, 4], 5)
    assert sorted(p.name for p in out.iterdir()) == ["page-0002.png", "page-0004.png"]
    empty = tmp_path / "none"
    empty.mkdir()
    assert await pdf.render_file_pages(
        source, empty, max_dim=64, numbers=[7], cpu_s=20, wall_s=40
    ) == ([], 5)
    locked = tmp_path / "locked.pdf"
    locked.write_bytes(encrypted_pdf())
    with pytest.raises(pdf.PdfRefused):
        await pdf.render_file_pages(locked, empty, max_dim=64, numbers=[1], cpu_s=20, wall_s=40)
    with pytest.raises(ValueError):
        await pdf.render_file_pages(source, empty, max_dim=64, numbers=[], cpu_s=20, wall_s=40)


def test_installing_pages_never_claims_a_partial_set(tmp_path: Path) -> None:
    blob = filestore.new_id()

    def scratch_with(*numbers: int) -> Path:
        scratch = copies.new_scratch(tmp_path, blob)
        for n in numbers:
            (scratch / f"page-{n:04d}.png").write_bytes(b"p%d" % n)
        return scratch

    copies.install_pages(tmp_path, blob, 700, scratch_with(2, 3), 4)
    directory = copies.set_dir(tmp_path, blob, 700)
    assert sorted(p.name for p in directory.iterdir()) == ["page-0002.png", "page-0003.png"]
    assert copies.set_meta(tmp_path, blob, 700) is None
    kept = (directory / "page-0002.png").stat().st_ino
    copies.install_pages(tmp_path, blob, 700, scratch_with(2, 4), 4)
    assert (directory / "page-0002.png").stat().st_ino == kept
    assert copies.set_meta(tmp_path, blob, 700) is None
    # Page 1 completes the set: now, and only now, it says so.
    copies.install_pages(tmp_path, blob, 700, scratch_with(1), 4)
    assert copies.complete_set(tmp_path, blob, 700, 4)
    assert [p.name for p in copies.copy_dir(tmp_path, blob).iterdir()] == ["pdf-700"]
    # A whole short document in one render moves in complete.
    other = filestore.new_id()
    scratch = copies.new_scratch(tmp_path, other)
    for n in (1, 2):
        (scratch / f"page-{n:04d}.png").write_bytes(b"x")
    copies.install_pages(tmp_path, other, 700, scratch, 2)
    assert copies.complete_set(tmp_path, other, 700, 2) and not scratch.exists()
