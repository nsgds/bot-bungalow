"""The attachment copies (``bungalow.copies``): their paths and what a row
may name, the image copy (the Simple upload's processing, never touching
other sizes), sets and their completeness (``meta.json`` and every page),
the repair that only adds files, remakes at the row's size in ``first``
mode that never write the database, the janitor's job (references, grace,
scratch, stray names, rename-first removal, its figure and report, read
only) — plus the store's side: a released blob takes its copies along, and
the preview cache neither counts nor clears them; and the whole-blob text
readers the send and the attachment GET use."""

import asyncio
import io
import json
import os
import shutil
import sqlite3
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import image_bytes, png_bytes
from fastapi import FastAPI
from pdf_fixtures import encrypted_pdf, simple_pdf
from PIL import Image
from test_attachments import wait_until
from test_files_janitor import DAY, HOUR, age
from test_files_upload import execute, new_project, put_file, query

from bungalow import attachments, copies, filestore, pdf
from bungalow.db import connect, db_path
from bungalow.routes import files as files_routes

# A stand-in for the pdfium worker that counts TOTAL pages whatever the
# file: strict refuses past the cap, first renders the first pages, pages
# renders the listed ones that exist.
STAND_IN = r"""
import json, sys
from pathlib import Path
out, max_pages, total = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
mode = sys.argv[4]
if mode == "strict" and total > max_pages:
    print(json.dumps({"error": "too_many_pages", "pages": total}))
    sys.exit(0)
if mode == "pages":
    listed = [int(n) for n in sys.argv[5].split(",")]
    written = [n for n in listed if n <= total]
    for n in written:
        (out / f"page-{n:04d}.png").write_bytes(b"P" * (100 + n))
    print(json.dumps({"pages": written, "total": total}))
    sys.exit(0)
rendered = min(total, max_pages)
for n in range(1, rendered + 1):
    (out / f"page-{n:04d}.png").write_bytes(b"P" * (100 + n))
print(json.dumps({"pages": total} if mode == "strict" else {"pages": rendered, "total": total}))
"""


def stand_in_worker(
    monkeypatch: pytest.MonkeyPatch, total: int, spawns: list[str], burn_s: float = 0
) -> None:
    """The stand-in, burning ``burn_s`` CPU seconds first when given."""
    script = f"import time\nwhile time.process_time() < {burn_s}: pass\n{STAND_IN}"

    def argv(
        source: Path,
        out_dir: Path,
        max_dim: int,
        max_pages: int,
        mode: str = "strict",
        max_bytes: Any = None,
        pages: Any = None,
    ) -> list[str]:
        spawns.append(mode)
        listed = [",".join(str(n) for n in pages)] if mode == "pages" else []
        return [
            sys.executable, "-c", script, str(out_dir), str(max_pages), str(total), mode, *listed
        ]

    monkeypatch.setattr(pdf, "worker_argv", argv)


async def project_file(
    app: FastAPI, client: httpx.AsyncClient, data: bytes, name: str, project_id: str | None = None
) -> dict[str, str]:
    """A file uploaded into a project: its ids and its blob's."""
    project_id = project_id or await new_project(client)
    response = await put_file(client, project_id, data, name)
    assert response.status_code == 201, response.text
    entry = response.json()["entry"]
    ((blob_id,),) = await query(
        app, "SELECT blob_id FROM project_file_versions WHERE id = ?", entry["latest"]["id"]
    )
    return {
        "project": project_id,
        "file": entry["id"],
        "version": entry["latest"]["id"],
        "blob": blob_id,
    }


async def stage_row(
    app: FastAPI,
    version_id: str,
    kind: str,
    dim: int | None,
    *,
    source_id: str | None = None,
    page: int | None = None,
) -> str:
    """An unsent attachment row referencing ``version_id``, as the attach
    route writes one."""
    row_id = filestore.new_id()
    await execute(
        app,
        "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
        " stored_path, token_estimate, created_at, source_id, page, version_id, copy_dim)"
        " VALUES (?, NULL, 'alice', ?, 'f', 'image/png', 1, NULL, 1, ?, ?, ?, ?, ?)",
        row_id,
        kind,
        attachments.now_iso(),
        source_id,
        page,
        version_id,
        dim,
    )
    return row_id


def plant_copy(data_dir: Path, blob_id: str, name: str, size: int, age_s: float = 60) -> Path:
    """An image copy (``image-…``) or a complete set (``pdf-<dim>``: its
    pages of ``size`` bytes each), last used ``age_s`` ago."""
    directory = copies.copy_dir(data_dir, blob_id)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    if name.startswith("pdf-"):
        dim = int(name.removeprefix("pdf-"))
        path.mkdir()
        for n in (1, 2):
            (path / f"page-{n:04d}.png").write_bytes(b"p" * size)
        (path / "meta.json").write_text(json.dumps({"pages": 2, "dim": dim}))
        age(path / "meta.json", age_s)
    else:
        path.write_bytes(b"i" * size)
        age(path, age_s)
    return path


def image_row(blob_id: str, dim: object, row_id: str = "img", size: int = 1) -> dict[str, Any]:
    return {
        "id": row_id,
        "kind": "image",
        "source_id": None,
        "page": None,
        "v_blob": blob_id,
        "copy_dim": dim,
        "size": size,
    }


def page_rows(blob_id: str, dim: object, pages: int, doc: str = "doc") -> list[dict[str, Any]]:
    return [
        {
            "id": f"{doc}-p{n}",
            "kind": "image",
            "source_id": doc,
            "page": n,
            "v_blob": blob_id,
            "copy_dim": dim,
            "size": 1,
        }
        for n in range(1, pages + 1)
    ]


@pytest.fixture
async def conn(app: FastAPI) -> AsyncIterator[aiosqlite.Connection]:
    await wait_until(lambda: app.state.store_janitor["swept_at"] is not None)
    connection = await connect(db_path(app.state.settings.data_dir))
    try:
        yield connection
    finally:
        await connection.close()


# --- paths -------------------------------------------------------------------------


def test_the_resolvers_refuse_what_a_row_cannot_name(tmp_path: Path) -> None:
    blob = filestore.new_id()
    assert copies.copy_dir(tmp_path, blob) == (tmp_path / "cache" / "attachments" / blob).resolve()
    for bad in ("../x", "A" * 32, "abc", "", "0" * 31 + "/"):
        with pytest.raises(ValueError):
            copies.copy_dir(tmp_path, bad)
    for dim in (0, -1, None, "2048", 2048.0, True):
        with pytest.raises(ValueError):
            copies.image_file(tmp_path, blob, dim)
        with pytest.raises(ValueError):
            copies.set_dir(tmp_path, blob, dim)
    for page in (0, None, "1", True):
        with pytest.raises(ValueError):
            copies.page_file(tmp_path, blob, 2048, page)
    with pytest.raises(ValueError):
        copies.row_copy(tmp_path, image_row("../../etc", 2048))
    assert copies.image_file(tmp_path, blob, 2048) is None
    assert copies.page_file(tmp_path, blob, 2048, 1) is None


def test_a_copy_path_never_leaves_the_cache(tmp_path: Path) -> None:
    blob = filestore.new_id()
    directory = copies.copy_dir(tmp_path, blob)
    directory.mkdir(parents=True)
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"s")
    (directory / "image-2048.png").symlink_to(outside)
    with pytest.raises(ValueError):
        copies.image_file(tmp_path, blob, 2048)


# --- the image copy ------------------------------------------------------------------


async def test_the_image_copy_is_the_simple_processing_and_keeps_other_sizes(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    data_dir = app.state.settings.data_dir
    data = image_bytes("JPEG", (300, 120))
    ids = await project_file(app, client, data, "p.jpg")
    other = plant_copy(data_dir, ids["blob"], "image-64.png", 5)
    path = copies.write_image(data_dir, ids["blob"], 100)
    assert path.name == "image-100.jpg"
    expected = attachments.decode_image(Image.open(io.BytesIO(data)), max_dim=100)
    assert path.read_bytes() == expected.data
    assert other.exists()
    assert oct(path.stat().st_mode & 0o777) == oct(filestore.FILE_MODE)
    assert not [p for p in path.parent.iterdir() if p.name.startswith(".tmp-")]
    assert copies.mime_of(path) == "image/jpeg"
    assert copies.mime_of(other) == "image/png"


def test_an_image_copy_is_touched_when_found(tmp_path: Path) -> None:
    blob = filestore.new_id()
    path = plant_copy(tmp_path, blob, "image-2048.png", 4, age_s=DAY)
    assert copies.image_file(tmp_path, blob, 2048) == path.resolve()
    assert time.time() - path.stat().st_mtime < 60


# --- sets --------------------------------------------------------------------------


def test_a_set_is_complete_only_with_its_meta_and_every_page(tmp_path: Path) -> None:
    blob = filestore.new_id()
    directory = plant_copy(tmp_path, blob, "pdf-2048", 3)
    assert copies.complete_set(tmp_path, blob, 2048, 2)
    assert not copies.complete_set(tmp_path, blob, 2048, 3)
    assert copies.set_meta(tmp_path, blob, 2048) == {"pages": 2, "dim": 2048}
    (directory / "page-0002.png").unlink()
    assert not copies.complete_set(tmp_path, blob, 2048, 2)
    assert copies.page_file(tmp_path, blob, 2048, 1) is not None  # one page is enough to read
    with pytest.raises(FileNotFoundError):
        copies.set_files(tmp_path, blob, 2048, 2)
    (directory / "page-0002.jpg").write_bytes(b"j")  # either extension
    assert copies.complete_set(tmp_path, blob, 2048, 2)
    (directory / "meta.json").unlink()
    assert not copies.complete_set(tmp_path, blob, 2048, 2)
    assert copies.set_meta(tmp_path, blob, 2048) is None
    (directory / "meta.json").write_text(json.dumps({"pages": 2, "dim": 1024}))
    assert not copies.complete_set(tmp_path, blob, 2048, 2)
    (directory / "meta.json").write_text("{not json")
    assert copies.set_meta(tmp_path, blob, 2048) is None


def test_installing_a_set_moves_it_in_or_repairs_without_replacing(tmp_path: Path) -> None:
    blob = filestore.new_id()
    scratch = copies.new_scratch(tmp_path, blob)
    for n in (1, 2, 3):
        (scratch / f"page-{n:04d}.png").write_bytes(b"new")
    copies.install_set(tmp_path, blob, 2048, scratch, 3)
    target = copies.set_dir(tmp_path, blob, 2048)
    assert copies.complete_set(tmp_path, blob, 2048, 3) and not scratch.exists()
    assert json.loads((target / "meta.json").read_text()) == {"pages": 3, "dim": 2048}

    (target / "page-0002.png").unlink()
    (target / "meta.json").unlink()
    (target / "page-0001.png").write_bytes(b"old")
    kept = (target / "page-0001.png").stat().st_ino
    scratch = copies.new_scratch(tmp_path, blob)
    for n in (1, 2, 3):
        (scratch / f"page-{n:04d}.png").write_bytes(b"fix")
    copies.install_set(tmp_path, blob, 2048, scratch, 3)
    assert (target / "page-0001.png").read_bytes() == b"old"
    assert (target / "page-0001.png").stat().st_ino == kept
    assert (target / "page-0002.png").read_bytes() == b"fix"
    assert copies.complete_set(tmp_path, blob, 2048, 3)
    assert not scratch.exists()
    assert [p.name for p in copies.copy_dir(tmp_path, blob).iterdir()] == ["pdf-2048"]

    # A complete set already there wins; the scratch just goes.
    scratch = copies.new_scratch(tmp_path, blob)
    (scratch / "page-0001.png").write_bytes(b"late")
    copies.install_set(tmp_path, blob, 2048, scratch, 3)
    assert (target / "page-0003.png").read_bytes() == b"new" and not scratch.exists()


def test_an_empty_copy_is_missing(tmp_path: Path) -> None:
    """An empty file (a crash before its data reached the disk) is a miss
    everywhere a copy is looked for, so it is made again."""
    blob = filestore.new_id()
    image = plant_copy(tmp_path, blob, "image-2048.png", 0)
    directory = plant_copy(tmp_path, blob, "pdf-2048", 3)
    assert copies.image_file(tmp_path, blob, 2048) is None
    assert copies.row_copy(tmp_path, image_row(blob, 2048)) is None
    (directory / "page-0002.png").write_bytes(b"")
    assert copies.page_file(tmp_path, blob, 2048, 2) is None
    assert not copies.complete_set(tmp_path, blob, 2048, 2)
    assert copies.pages_there(tmp_path, blob, 2048, [1, 2]) == {1: directory / "page-0001.png"}
    with pytest.raises(FileNotFoundError):
        copies.set_files(tmp_path, blob, 2048, 2)
    image.write_bytes(b"i")
    assert copies.image_file(tmp_path, blob, 2048) == image.resolve()


def test_a_repair_replaces_an_empty_page_and_meta(tmp_path: Path) -> None:
    blob = filestore.new_id()
    target = plant_copy(tmp_path, blob, "pdf-2048", 3)
    kept = (target / "page-0001.png").stat().st_ino
    (target / "page-0002.png").write_bytes(b"")
    (target / "meta.json").write_bytes(b"")
    scratch = copies.new_scratch(tmp_path, blob)
    for n in (1, 2):
        (scratch / f"page-{n:04d}.png").write_bytes(b"fix")
    copies.install_set(tmp_path, blob, 2048, scratch, 2)
    assert (target / "page-0001.png").stat().st_ino == kept
    assert (target / "page-0002.png").read_bytes() == b"fix"
    assert copies.set_meta(tmp_path, blob, 2048) == {"pages": 2, "dim": 2048}
    assert copies.complete_set(tmp_path, blob, 2048, 2) and not scratch.exists()
    assert [p.name for p in copies.copy_dir(tmp_path, blob).iterdir()] == ["pdf-2048"]


async def test_copies_reach_the_disk_before_their_names_do(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every page, ``meta.json`` and an image copy are synced while still
    under their scratch names, and the directory after the rename."""
    data_dir = app.state.settings.data_dir
    ids = await project_file(app, client, png_bytes((40, 30)), "p.png")
    synced: list[str] = []
    real = os.fsync
    blob_dir = str(copies.copy_dir(data_dir, ids["blob"]))

    def spy(fd: int) -> None:
        path = os.readlink(f"/proc/self/fd/{fd}")
        if path.startswith(blob_dir):
            synced.append(path)
        real(fd)

    monkeypatch.setattr(os, "fsync", spy)
    path = copies.write_image(data_dir, ids["blob"], 32)
    assert len(synced) == 2
    assert synced[0].startswith(f"{blob_dir}/.tmp-") and synced[1] == blob_dir
    assert path.exists()

    synced.clear()
    scratch = copies.new_scratch(data_dir, ids["blob"])
    for n in (1, 2):
        (scratch / f"page-{n:04d}.png").write_bytes(b"page")
    copies.install_set(data_dir, ids["blob"], 2048, scratch, 2)
    assert synced == [
        f"{scratch}/page-0001.png",
        f"{scratch}/page-0002.png",
        f"{scratch}/meta.json",
        str(scratch),
        blob_dir,
    ]


# --- remakes -----------------------------------------------------------------------


async def test_a_remake_makes_a_missing_image_at_the_rows_size(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    data_dir = app.state.settings.data_dir
    assert app.state.settings.max_image_dim == 2048
    ids = await project_file(app, client, png_bytes((900, 300)), "wide.png")
    row = image_row(ids["blob"], 600, size=10)
    remade = await copies.remake(app, "alice", [row], min_free_bytes=0)
    path = copies.image_file(data_dir, ids["blob"], 600)
    assert path is not None and path.name == "image-600.png"
    with Image.open(path) as image:
        assert image.size == (600, 200)
    assert remade.on_disk == {"img": path.stat().st_size}
    assert remade.missing_attachments == 0 and not remade.low_disk
    assert copies.image_file(data_dir, ids["blob"], 2048) is None


async def test_a_remake_renders_the_pages_a_chat_needs_and_no_others(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file now counts one page more than the chat was sent (a newer
    pdfium): the remake still yields its pages instead of refusing, and a
    set that isn't the whole document never claims to be."""
    data_dir = app.state.settings.data_dir
    ids = await project_file(app, client, simple_pdf(3), "r.pdf")
    spawns: list[str] = []
    stand_in_worker(monkeypatch, 4, spawns)
    rows = page_rows(ids["blob"], 700, 3)
    remade = await copies.remake(app, "alice", rows, min_free_bytes=0)
    assert spawns == ["pages"]
    assert remade.missing_attachments == 0
    assert remade.on_disk == {"doc-p1": 101, "doc-p2": 102, "doc-p3": 103}
    assert copies.set_meta(data_dir, ids["blob"], 700) is None
    assert copies.page_file(data_dir, ids["blob"], 700, 4) is None


async def test_a_remake_by_page_set_renders_only_the_pages_named(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pages 150 and 152 of a long file render as those two pages, never
    pages 1 to 152; the set completes (and says so) only when it holds
    every page."""
    data_dir = app.state.settings.data_dir
    ids = await project_file(app, client, simple_pdf(3), "long.pdf")
    spawns: list[str] = []
    stand_in_worker(monkeypatch, 200, spawns)
    rows = [row for row in page_rows(ids["blob"], 700, 152) if row["page"] in (150, 152)]
    remade = await copies.remake(app, "alice", rows, min_free_bytes=0)
    assert spawns == ["pages"]
    assert remade.on_disk == {"doc-p150": 250, "doc-p152": 252}
    directory = copies.set_dir(data_dir, ids["blob"], 700)
    assert sorted(p.name for p in directory.iterdir()) == ["page-0150.png", "page-0152.png"]
    assert copies.set_meta(data_dir, ids["blob"], 700) is None
    # A short file whose every page a chat names completes its set.
    short = await project_file(app, client, simple_pdf(2), "short.pdf")
    stand_in_worker(monkeypatch, 2, spawns)
    await copies.remake(
        app, "alice", page_rows(short["blob"], 700, 2), min_free_bytes=0
    )
    assert copies.complete_set(data_dir, short["blob"], 700, 2)


async def test_a_remake_repairs_one_missing_page(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = app.state.settings.data_dir
    ids = await project_file(app, client, simple_pdf(2), "r.pdf")
    directory = plant_copy(data_dir, ids["blob"], "pdf-2048", 9)
    kept = (directory / "page-0001.png").stat().st_ino
    (directory / "page-0002.png").unlink()
    spawns: list[str] = []
    stand_in_worker(monkeypatch, 2, spawns)
    remade = await copies.remake(
        app, "alice", page_rows(ids["blob"], 2048, 2), min_free_bytes=0
    )
    assert remade.on_disk == {"doc-p1": 9, "doc-p2": 102}
    assert (directory / "page-0001.png").stat().st_ino == kept
    assert spawns == ["pages"]
    assert copies.complete_set(data_dir, ids["blob"], 2048, 2)


async def test_a_remake_has_the_budget_any_attach_could_have_had(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PDF that rendered within a high page cap's budget at attach time
    renders again after its copies are lost, though its own page count
    would allow far less."""
    data_dir = app.state.settings.data_dir
    ids = await project_file(app, client, simple_pdf(2), "heavy.pdf")
    monkeypatch.setattr(pdf, "RENDER_CPU_SECONDS", 1)
    monkeypatch.setattr(pdf, "RENDER_CPU_PER_PAGE_S", 0.015)
    assert pdf.cpu_budget(10) == 1 and pdf.cpu_budget(200) == 3
    spawns: list[str] = []
    stand_in_worker(monkeypatch, 10, spawns, burn_s=1.8)
    made = await copies.render_for_attach(
        app, "alice", ids["blob"], 2048, 200, 1 << 30
    )
    assert made["installed"] and made["pages"] == 10
    shutil.rmtree(copies.copies_root(data_dir))
    remade = await copies.remake(
        app, "alice", page_rows(ids["blob"], 2048, 10), min_free_bytes=0
    )
    assert spawns == ["strict", "pages"]
    assert remade.missing_attachments == 0
    assert copies.complete_set(data_dir, ids["blob"], 2048, 10)


async def test_a_remake_fails_soft_and_never_settles_the_pdf(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settled: list[Any] = []

    async def forbidden(*args: Any, **kwargs: Any) -> None:
        settled.append(args)

    monkeypatch.setattr(files_routes, "_settle_pdf", forbidden)
    ids = await project_file(app, client, encrypted_pdf(), "locked.pdf")
    project_id = ids["project"]
    again = await project_file(app, client, encrypted_pdf(), "again.pdf", project_id)
    assert again["blob"] == ids["blob"]
    gone = image_row(filestore.new_id(), 2048, row_id="gone")
    bad_dim = image_row(ids["blob"], None, row_id="nodim")
    rows = [*page_rows(ids["blob"], 2048, 1), gone, bad_dim]
    remade = await copies.remake(app, "alice", rows, min_free_bytes=0)
    assert remade.on_disk == {"doc-p1": 0, "gone": 0, "nodim": 0}
    assert remade.missing_attachments == 3
    assert settled == []
    assert await query(app, "SELECT reader, reader_note, pdf_pages FROM project_file_versions") == [
        ("pdf", None, None),
        ("pdf", None, None),
    ]


async def test_a_remake_below_the_disk_floor_makes_nothing(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    ids = await project_file(app, client, png_bytes(), "p.png")
    remade = await copies.remake(
        app, "alice", [image_row(ids["blob"], 64)], min_free_bytes=1 << 62
    )
    assert remade.low_disk and remade.missing_attachments == 1
    assert copies.image_file(app.state.settings.data_dir, ids["blob"], 64) is None


async def test_stop_between_blobs_skips_the_rest(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await project_file(app, client, png_bytes((8, 8)), "a.png")
    second = await project_file(app, client, png_bytes((9, 9)), "b.png")
    stop = asyncio.Event()
    real = copies.ensure_image
    made: list[str] = []

    async def then_stop(app: Any, uid: str, blob_id: str, dim: int, project: Any = None) -> Any:
        made.append(blob_id)
        result = await real(app, uid, blob_id, dim, project)
        stop.set()
        return result

    monkeypatch.setattr(copies, "ensure_image", then_stop)
    rows = [image_row(first["blob"], 64, "a"), image_row(second["blob"], 64, "b")]
    remade = await copies.remake(app, "alice", rows, min_free_bytes=0, stop=stop)
    assert made == [first["blob"]]
    assert remade.on_disk["a"] > 0 and remade.on_disk["b"] == 0
    assert remade.missing_attachments == 1


async def test_a_reuse_and_a_remake_hit_refresh_the_copy_for_the_janitor(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    data_dir = app.state.settings.data_dir
    blob = filestore.new_id()
    image = plant_copy(data_dir, blob, "image-2048.png", 4, age_s=2 * HOUR)
    pages = plant_copy(data_dir, blob, "pdf-2048", 4, age_s=2 * HOUR)
    assert copies.image_file(data_dir, blob, 2048) is not None
    remade = await copies.remake(
        app, "alice", page_rows(blob, 2048, 2), min_free_bytes=0
    )
    assert remade.missing_attachments == 0
    state: dict[str, Any] = {}
    assert await copies.sweep(conn, data_dir, state) == {"copies_removed": {"count": 0, "bytes": 0}}
    assert image.exists() and pages.exists()
    age(image, 2 * HOUR)
    age(pages / "meta.json", 2 * HOUR)
    report = await copies.sweep(conn, data_dir, state)
    set_bytes = 2 * 4 + len(json.dumps({"pages": 2, "dim": 2048}))
    assert report == {"copies_removed": {"count": 2, "bytes": 4 + set_bytes}}
    assert not image.exists() and not pages.exists()


# --- the janitor -------------------------------------------------------------------


async def test_the_sweep_keeps_what_rows_reference_and_what_is_young(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    data_dir = app.state.settings.data_dir
    picture = await project_file(app, client, png_bytes(), "p.png")
    document = await project_file(app, client, simple_pdf(2), "d.pdf", picture["project"])
    await stage_row(app, picture["version"], "image", 2048)
    doc_row = await stage_row(app, document["version"], "document", 1024)
    await stage_row(app, document["version"], "image", 1024, source_id=doc_row, page=1)
    wanted_image = plant_copy(data_dir, picture["blob"], "image-2048.png", 10, 3 * DAY)
    wanted_set = plant_copy(data_dir, document["blob"], "pdf-1024", 10, 3 * DAY)
    old_image = plant_copy(data_dir, picture["blob"], "image-1024.jpg", 20, 2 * HOUR)
    old_set = plant_copy(data_dir, document["blob"], "pdf-2048", 30, 2 * HOUR)
    young = plant_copy(data_dir, document["blob"], "image-512.png", 40, 60)
    lone = plant_copy(data_dir, filestore.new_id(), "pdf-64", 5, 2 * HOUR)
    stale_tmp = copies.copy_dir(data_dir, picture["blob"]) / ".tmp-stale"
    stale_tmp.mkdir()
    (stale_tmp / "page-0001.png").write_bytes(b"x" * 7)
    age(stale_tmp, 2 * HOUR)
    fresh_tmp = copies.copy_dir(data_dir, picture["blob"]) / ".tmp-fresh"
    fresh_tmp.write_bytes(b"y")
    stray = copies.copies_root(data_dir) / "not-a-blob"
    stray.write_bytes(b"z" * 3)
    empty = copies.copy_dir(data_dir, filestore.new_id())
    empty.mkdir()
    state: dict[str, Any] = {}
    report = await copies.sweep(conn, data_dir, state)
    meta = len(json.dumps({"pages": 2, "dim": 2048}))
    set_bytes = 2 * 30 + meta
    lone_bytes = 2 * 5 + len(json.dumps({"pages": 2, "dim": 64}))
    assert report == {
        "copies_removed": {
            "count": 5,
            "bytes": 20 + set_bytes + lone_bytes + 7 + 3,
        }
    }
    assert wanted_image.exists() and wanted_set.exists() and young.exists() and fresh_tmp.exists()
    assert not old_image.exists() and not old_set.exists() and not stale_tmp.exists()
    assert not lone.parent.exists() and not stray.exists() and not empty.exists()
    assert (
        state["copies_bytes"]
        == copies.measure(data_dir)
        == filestore._tree_bytes(copies.copies_root(data_dir))
    )
    kept_set = 2 * 10 + len(json.dumps({"pages": 2, "dim": 1024}))
    assert state["copies_bytes"] == 10 + kept_set + 40 + 1


async def test_an_interrupted_removal_leaves_scratch_not_a_partial_set(
    app: FastAPI, conn: aiosqlite.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = app.state.settings.data_dir
    blob = filestore.new_id()
    plant_copy(data_dir, blob, "pdf-2048", 5, 2 * HOUR)

    def interrupted(path: Any, ignore_errors: bool = False) -> None:
        (Path(path) / "page-0001.png").unlink()
        raise OSError("interrupted")

    monkeypatch.setattr(shutil, "rmtree", interrupted)
    await copies.sweep(conn, data_dir, {})
    left = sorted(p.name for p in copies.copy_dir(data_dir, blob).iterdir())
    assert not any(name.startswith("pdf-") for name in left)
    assert len(left) == 1 and left[0].startswith(".tmp-")
    assert copies.page_file(data_dir, blob, 2048, 2) is None
    monkeypatch.undo()
    age(copies.copy_dir(data_dir, blob) / left[0], 2 * HOUR)
    await copies.sweep(conn, data_dir, {})
    assert not copies.copy_dir(data_dir, blob).exists()


async def test_the_copies_sweep_never_writes_the_database(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection
) -> None:
    data_dir = app.state.settings.data_dir
    picture = await project_file(app, client, png_bytes(), "p.png")
    await stage_row(app, picture["version"], "image", 2048)
    unused = plant_copy(data_dir, picture["blob"], "image-64.png", 3, 2 * HOUR)
    denied: list[tuple[Any, ...]] = []
    reads = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}

    def authorizer(action: int, *args: Any) -> int:
        if action in reads:
            return sqlite3.SQLITE_OK
        denied.append((action, *args))
        return sqlite3.SQLITE_DENY

    await conn.set_authorizer(authorizer)
    await copies.sweep(conn, data_dir, {})
    assert denied == []
    assert not unused.exists()
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        await conn.execute("UPDATE attachments SET copy_dim = copy_dim")


# --- the store and the preview cache ----------------------------------------------------


def test_releasing_a_blob_takes_its_copies(tmp_path: Path) -> None:
    blob = filestore.new_id()
    plant_copy(tmp_path, blob, "image-2048.png", 3)
    plant_copy(tmp_path, blob, "pdf-2048", 3)
    other = plant_copy(tmp_path, filestore.new_id(), "image-2048.png", 3)
    filestore.unlink_blobs(tmp_path, [blob])
    assert not copies.copy_dir(tmp_path, blob).exists()
    assert other.exists()


def test_the_preview_budget_counts_previews_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview = filestore.preview_dir(tmp_path, filestore.new_id())
    preview.mkdir(parents=True)
    (preview / "image-2048.png").write_bytes(b"v" * 10)
    age(preview / "image-2048.png", 3 * DAY)
    heavy = plant_copy(tmp_path, filestore.new_id(), "image-2048.png", 1000)
    monkeypatch.setattr(filestore, "CACHE_BUDGET_BYTES", 100)
    assert filestore.evict_cache(tmp_path) == 10
    assert (preview / "image-2048.png").exists() and heavy.exists()


async def test_clearing_and_sweeping_the_preview_cache_leave_copies(
    app: FastAPI, conn: aiosqlite.Connection
) -> None:
    data_dir = app.state.settings.data_dir
    blob = filestore.new_id()
    image = plant_copy(data_dir, blob, "image-2048.png", 3, 60 * DAY)
    pages = plant_copy(data_dir, blob, "pdf-2048", 3, 60 * DAY)
    state = {"cache_bytes": 0, "cache_reckoned": 0, "cache_measured_at": None}
    await filestore.sweep_cache(conn, data_dir, state)
    result = await filestore.clear_cache(data_dir, frozenset, state)
    assert result == {"removed_bytes": 0, "cache_bytes": 0}
    assert state["cache_bytes"] == 0
    assert image.exists() and pages.exists()


# --- text ----------------------------------------------------------------------------

TEXT = "naïve café — 日本語 ✓\n" * 50


@pytest.mark.parametrize(
    ("encoding", "data"),
    [
        ("utf-8", TEXT.encode()),
        ("utf-8-bom", b"\xef\xbb\xbf" + TEXT.encode()),
        ("utf-16", TEXT.encode("utf-16")),
        ("utf-16", b"\xfe\xff" + TEXT.encode("utf-16-be")),
        ("utf-32", TEXT.encode("utf-32")),
    ],
)
def test_the_text_readers_give_utf8_without_the_bom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, encoding: str, data: bytes
) -> None:
    path = tmp_path / "blob"
    path.write_bytes(data)
    assert filestore.read_text(path, encoding) == TEXT
    monkeypatch.setattr(filestore, "TEXT_CHUNK_BYTES", 7)  # splits characters
    chunks = list(filestore.iter_utf8(path, encoding))
    assert len(chunks) > 1
    assert b"".join(chunks) == TEXT.encode()


def test_the_text_readers_refuse_an_unknown_encoding(tmp_path: Path) -> None:
    path = tmp_path / "blob"
    path.write_bytes(b"x")
    for encoding in ("latin-1", None):
        with pytest.raises(KeyError):
            filestore.read_text(path, encoding)
    with pytest.raises(KeyError):
        filestore.iter_utf8(path, "latin-1")
    path.write_bytes(b"\xff\xfe\x00\xd8")  # a lone surrogate
    with pytest.raises(UnicodeDecodeError):
        filestore.read_text(path, "utf-16")
