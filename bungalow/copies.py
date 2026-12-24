"""Attachment copies: the pictures a project file is sent as — a scaled
image, or pages of a PDF — made when the file is attached or a tool shows it,
and remade when missing (after a restore, or a hand deletion). Derived data
under the cache, outside the preview cache's budget and every quota, never
backed up::

    cache/attachments/<blob_id>/image-<dim>.<png|jpg>          a scaled image
    cache/attachments/<blob_id>/pdf-<dim>/meta.json            {"pages": n, "dim": d}
    cache/attachments/<blob_id>/pdf-<dim>/page-NNNN.<png|jpg>  pages, by number
    cache/attachments/<blob_id>/.tmp-<uuid>[/]                 scratch, or a copy being removed

Keyed by blob (identical bytes of one person share a copy; blobs are per
user) and by the size an attachment row records (``copy_dim``): copies at
other sizes coexist, since an older chat may still send one. Files are
written once into scratch, synced, and renamed into place; an empty file
counts as missing. A set may hold any pages, each under its own number:
``meta.json`` claims the whole document — its page count, every page from
1 to it there — and is written only when that is true (an attach's strict
render, or pages rendered one by one that complete the set); a set without
one is partial, and a reader needs only the pages it names. A repair or a
page render only adds files or replaces empty ones, and removal renames
aside first, so a reader finds a page whole or not at all. A reuse touches
the copy (or the set: its ``meta.json``, else its directory), so the
janitor's grace covers the time until its rows are committed; the janitor
(``sweep``) removes what no attachment row references. Attach renders are
strict (``bungalow.pdf``'s page cap); remakes and a tool's pictures render
only the pages asked for, whatever the file's length now. Nothing here
writes the database. Logs carry ids and counts."""

import asyncio
import contextlib
import errno
import functools
import json
import os
import stat
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiosqlite
from fastapi import FastAPI
from PIL import Image

from bungalow import attachments, filestore, gates, limits, pdf
from bungalow.log import logger

COPIES_DIR = "attachments"
# A copy no attachment row references is removed once unused this long.
COPY_GRACE_S = 3600
# What writing one copy may take on disk, for the free-disk floor: two
# 2048-pixel images at worst; a page, generously.
COPY_IMAGE_EXTRA = 32 * filestore.MIB
PAGE_EXTRA = 4 * filestore.MIB
_EXTENSIONS = ("png", "jpg")


# --- paths -----------------------------------------------------------------------


def copies_root(data_dir: Path) -> Path:
    return data_dir / filestore.CACHE_DIR / COPIES_DIR


def copy_dir(data_dir: Path, blob_id: str) -> Path:
    return filestore._confined(copies_root(data_dir), filestore._checked_id(blob_id))


def checked_dim(dim: object) -> int:
    """A copy size read off a row: a positive int, else ``ValueError`` (the
    row's copy is then "not available", never a path)."""
    if isinstance(dim, bool) or not isinstance(dim, int) or dim < 1:
        raise ValueError("not a copy size")
    return dim


def set_dir(data_dir: Path, blob_id: str, dim: object) -> Path:
    return filestore._confined(copy_dir(data_dir, blob_id), f"pdf-{checked_dim(dim)}")


def _present(path: Path) -> bool:
    """A regular file with bytes in it: an empty one (a crash before its
    data reached the disk) is missing, so it is made again."""
    try:
        found = os.stat(path)
    except OSError:
        return False
    return stat.S_ISREG(found.st_mode) and found.st_size > 0


def _file(directory: Path, stem: str) -> Path | None:
    for extension in _EXTENSIONS:
        path = filestore._confined(directory, f"{stem}.{extension}")
        if _present(path):
            return path
    return None


def _page_stem(number: int) -> str:
    return f"page-{number:04d}"


def mime_of(path: Path) -> str:
    """The copy's type from the file itself: a remake by a newer library in
    the other format is still labelled right."""
    return "image/jpeg" if path.suffix == ".jpg" else "image/png"


def image_file(data_dir: Path, blob_id: str, dim: object) -> Path | None:
    """The blob's image copy at ``dim``, touched, or None."""
    path = _file(copy_dir(data_dir, blob_id), f"image-{checked_dim(dim)}")
    if path is None:
        return None
    try:
        os.utime(path)
    except FileNotFoundError:
        return None
    return path


def page_file(data_dir: Path, blob_id: str, dim: object, number: object) -> Path | None:
    """Page ``number`` (1-based) of the blob's set at ``dim``, or None. Only
    that page's file is needed, complete set or not."""
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError("not a page number")
    return _file(set_dir(data_dir, blob_id, dim), _page_stem(number))


def _meta_pages(directory: Path, dim: int) -> int | None:
    try:
        meta = json.loads((directory / "meta.json").read_text())
        pages, made_at = int(meta["pages"]), int(meta["dim"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return pages if pages >= 1 and made_at == dim else None


def set_meta(data_dir: Path, blob_id: str, dim: object) -> dict[str, int] | None:
    """The set's ``{pages, dim}`` from its ``meta.json`` (touched), or None
    when there is none or it doesn't parse."""
    directory = set_dir(data_dir, blob_id, dim)
    pages = _meta_pages(directory, checked_dim(dim))
    if pages is None:
        return None
    try:
        os.utime(directory / "meta.json")
    except FileNotFoundError:
        return None
    return {"pages": pages, "dim": checked_dim(dim)}


def complete_set(data_dir: Path, blob_id: str, dim: object, pages: int) -> bool:
    """Whether the set's ``meta.json`` names ``pages`` at ``dim`` and every
    page from 1 to ``pages`` is there (either extension, not empty)."""
    directory = set_dir(data_dir, blob_id, dim)
    return _meta_pages(directory, checked_dim(dim)) == pages and all(
        _file(directory, _page_stem(number)) is not None for number in range(1, pages + 1)
    )


def touch_set(data_dir: Path, blob_id: str, dim: object) -> None:
    """Mark the set at ``dim`` used, as the janitor reads it: its
    ``meta.json`` when it has one, else the set's directory."""
    directory = set_dir(data_dir, blob_id, dim)
    for target in (directory / "meta.json", directory):
        try:
            os.utime(target)
        except FileNotFoundError:
            continue
        return


def pages_there(
    data_dir: Path, blob_id: str, dim: object, numbers: Iterable[int]
) -> dict[int, Path]:
    """The pages among ``numbers`` the set at ``dim`` holds (not empty),
    complete set or not; the set is marked used when it holds any."""
    directory = set_dir(data_dir, blob_id, dim)
    found: dict[int, Path] = {}
    for number in numbers:
        path = _file(directory, _page_stem(number))
        if path is not None:
            found[number] = path
    if found:
        touch_set(data_dir, blob_id, dim)
    return found


def set_files(data_dir: Path, blob_id: str, dim: object, pages: int) -> list[tuple[Path, int]]:
    """Every page of the set with its size; ``FileNotFoundError`` when one
    is missing (a copy that vanished is a miss)."""
    found: list[tuple[Path, int]] = []
    for number in range(1, pages + 1):
        path = page_file(data_dir, blob_id, dim, number)
        if path is None:
            raise FileNotFoundError(number)
        found.append((path, path.stat().st_size))
    return found


def _field(row: Mapping[str, Any] | aiosqlite.Row, key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def row_copy(data_dir: Path, row: Mapping[str, Any] | aiosqlite.Row) -> Path | None:
    """The copy an image row (a top-level image, or a page) of a project
    file sends, or None when it is missing. ``ValueError`` when the row
    can't name one (no blob, no positive ``copy_dim``)."""
    blob_id, dim = _field(row, "v_blob"), _field(row, "copy_dim")
    if _field(row, "source_id") is not None:
        return page_file(data_dir, blob_id, dim, _field(row, "page"))
    return image_file(data_dir, blob_id, dim)


# --- writing ---------------------------------------------------------------------


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_synced(path: Path, data: bytes, project_id: str | None = None) -> None:
    filestore._write_new(path, data, project_id)
    _sync(path)


def write_image(data_dir: Path, blob_id: str, dim: int, project_id: str | None = None) -> Path:
    """Decode the blob into its copy at ``dim`` — a Simple image upload's
    processing — never touching its copies at other sizes. Raises what the
    decoder raises, or ``OSError``; for the transcode pool."""
    dim = checked_dim(dim)
    blob = filestore.blob_path(data_dir, blob_id)
    with (
        filestore.open_blob(blob, project_id) as handle,
        Image.open(handle, formats=attachments.IMAGE_FORMATS) as image,
    ):
        processed = attachments.decode_image(image, max_dim=dim)
    directory = copy_dir(data_dir, blob_id)
    filestore.make_dirs(directory)
    scratch = directory / f".tmp-{filestore.new_id()}"
    target = directory / f"image-{dim}.{processed.extension}"
    try:
        _write_synced(scratch, processed.data, project_id)
        os.replace(scratch, target)
    except BaseException:
        filestore._remove(scratch)
        raise
    filestore._fsync_dir(directory)
    return target


def new_scratch(data_dir: Path, blob_id: str) -> Path:
    directory = copy_dir(data_dir, blob_id)
    filestore.make_dirs(directory)
    scratch = directory / f".tmp-{filestore.new_id()}"
    os.mkdir(scratch, filestore.DIR_MODE)
    return scratch


def _scratch_pages(scratch: Path) -> list[tuple[Path, int]]:
    return [(path, path.lstat().st_size) for path in sorted(scratch.glob("page-*.*"))]


def _link_in(blob_dir: Path, source: Path, target: Path) -> None:
    """``source`` linked in at ``target``, or over an empty file there."""
    try:
        os.link(source, target)
    except FileExistsError:
        if _present(target):
            return
        temp = blob_dir / f".tmp-{filestore.new_id()}"
        os.link(source, temp)
        os.replace(temp, target)


def install_set(data_dir: Path, blob_id: str, dim: int, scratch: Path, pages: int) -> None:
    """Finish a render: the pages and ``meta.json`` synced to disk in the
    scratch, then the scratch renamed into place when no set is there; a
    complete set already there wins; an incomplete one is repaired — each
    missing or empty page linked in from the scratch (a page with bytes is
    never replaced, so a reader is safe) and ``meta.json`` replaced when
    absent or wrong. The scratch is gone after."""
    target = set_dir(data_dir, blob_id, dim)
    blob_dir = copy_dir(data_dir, blob_id)
    meta = json.dumps({"pages": pages, "dim": dim}).encode()
    try:
        for path, _ in _scratch_pages(scratch):
            _sync(path)
        _write_synced(scratch / "meta.json", meta)
        filestore._fsync_dir(scratch)
        try:
            os.rename(scratch, target)
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
        else:
            filestore._fsync_dir(blob_dir)
            return
        if complete_set(data_dir, blob_id, dim, pages):
            return
        for path, _ in _scratch_pages(scratch):
            if _file(target, path.stem) is None:
                _link_in(blob_dir, path, target / path.name)
        if _meta_pages(target, dim) != pages:
            fresh = blob_dir / f".tmp-{filestore.new_id()}"
            _write_synced(fresh, meta)
            os.replace(fresh, target / "meta.json")
        filestore._fsync_dir(target)
    finally:
        filestore._remove(scratch)


def install_pages(data_dir: Path, blob_id: str, dim: int, scratch: Path, total: int) -> None:
    """Finish a render of chosen pages: each synced in the scratch, then the
    scratch renamed into place when no set is there, or each missing or
    empty page linked in (a page with bytes is never replaced). ``meta.json``
    is written only when the set then holds every page from 1 to ``total``
    — a partial set never claims to be complete. The scratch is gone after."""
    target = set_dir(data_dir, blob_id, dim)
    blob_dir = copy_dir(data_dir, blob_id)
    meta = json.dumps({"pages": total, "dim": dim}).encode()
    try:
        rendered = _scratch_pages(scratch)
        for path, _ in rendered:
            _sync(path)
        numbers = {int(path.stem.removeprefix("page-")) for path, _ in rendered}
        if total >= 1 and numbers == set(range(1, total + 1)):
            _write_synced(scratch / "meta.json", meta)
        filestore._fsync_dir(scratch)
        try:
            os.rename(scratch, target)
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
        else:
            filestore._fsync_dir(blob_dir)
            return
        for path, _ in rendered:
            if _file(target, path.stem) is None:
                _link_in(blob_dir, path, target / path.name)
        if (
            total >= 1
            and _meta_pages(target, dim) != total
            and all(_file(target, _page_stem(n)) is not None for n in range(1, total + 1))
        ):
            fresh = blob_dir / f".tmp-{filestore.new_id()}"
            _write_synced(fresh, meta)
            os.replace(fresh, target / "meta.json")
        filestore._fsync_dir(target)
    finally:
        filestore._remove(scratch)


async def ensure_image(
    app: FastAPI, uid: str, blob_id: str, dim: int, project_id: str | None = None
) -> tuple[Path, bool]:
    """The blob's image copy at ``dim``, made when missing: ``(path, made)``.
    One task per blob and size; under the person's decode gate, where a copy
    that appeared meanwhile is used instead."""
    return await gates.shared(
        app.state,
        ("copy-image", blob_id, dim),
        functools.partial(_make_image, app, uid, blob_id, dim, project_id),
        projects=[project_id],
    )


async def _make_image(
    app: FastAPI, uid: str, blob_id: str, dim: int, project_id: str | None
) -> tuple[Path, bool]:
    data_dir = app.state.settings.data_dir
    async with gates.decode_gate(app, uid):
        found = await asyncio.to_thread(image_file, data_dir, blob_id, dim)
        if found is not None:
            return found, False
        path = await gates.in_pool(
            gates.TRANSCODE_POOL, write_image, data_dir, blob_id, dim, filestore.sealing(project_id)
        )
    return path, True


async def render_for_attach(
    app: FastAPI,
    uid: str,
    blob_id: str,
    dim: int,
    cap: int,
    max_bytes: int,
    expected: int | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Every page of the blob's PDF at ``dim``, rendered strictly (past
    ``cap`` pages the worker refuses, ``pdf.PdfRefused`` naming the count):
    ``{pages, bytes, installed}``. A render whose pages come to more than
    ``max_bytes`` is removed at once and never installed. One task per
    blob, size and cap; under the person's decode gate and then the
    app-wide render gate, where a complete set that appeared meanwhile
    (with ``expected`` pages, when given) is used instead. Raises
    ``pdf.PdfRefused``, ``pdf.PdfWorkerFailed`` and ``OSError``."""
    return await gates.shared(
        app.state,
        ("copy-pdf", blob_id, dim, "attach", cap),
        functools.partial(
            _render_attach, app, uid, blob_id, dim, cap, max_bytes, expected, project_id
        ),
        projects=[project_id],
    )


def _usable_set(
    data_dir: Path, blob_id: str, dim: int, cap: int, expected: int | None
) -> dict[str, Any] | None:
    meta = set_meta(data_dir, blob_id, dim)
    if meta is None or meta["pages"] > cap or expected not in (None, meta["pages"]):
        return None
    if not complete_set(data_dir, blob_id, dim, meta["pages"]):
        return None
    try:
        files = set_files(data_dir, blob_id, dim, meta["pages"])
    except FileNotFoundError:
        return None
    return {"pages": meta["pages"], "bytes": sum(size for _, size in files), "installed": True}


async def _render_attach(
    app: FastAPI,
    uid: str,
    blob_id: str,
    dim: int,
    cap: int,
    max_bytes: int,
    expected: int | None,
    project_id: str | None,
) -> dict[str, Any]:
    data_dir = app.state.settings.data_dir
    async with gates.decode_gate(app, uid), gates.render_gate(app):
        found = await asyncio.to_thread(_usable_set, data_dir, blob_id, dim, cap, expected)
        if found is not None:
            return found
        scratch = await asyncio.to_thread(new_scratch, data_dir, blob_id)
        try:
            verdict = await pdf.run_worker(
                filestore.blob_path(data_dir, blob_id),
                scratch,
                max_dim=dim,
                max_pages=cap,
                mode="strict",
                cpu_s=pdf.cpu_budget(cap),
                wall_s=pdf.wall_budget(cap),
                project_id=filestore.sealing(project_id),
            )
            pages = verdict.get("pages")
            files = await asyncio.to_thread(_scratch_pages, scratch)
            if not isinstance(pages, int) or isinstance(pages, bool) or pages < 1:
                raise pdf.PdfWorkerFailed("malformed output")
            if len(files) != pages:
                raise pdf.PdfWorkerFailed("malformed output")
            total = sum(size for _, size in files)
            if total > max_bytes:
                return {"pages": pages, "bytes": total, "installed": False}
            await asyncio.to_thread(install_set, data_dir, blob_id, dim, scratch, pages)
        finally:
            await asyncio.to_thread(filestore._remove, scratch)
    return {"pages": pages, "bytes": total, "installed": True}


# --- remakes ---------------------------------------------------------------------


@dataclass(slots=True)
class Remade:
    """After a remake: every row's copy size on disk now (0 when missing),
    how many of the person's attachments (a PDF once) and how many pictures
    a tool showed still lack a picture, and whether the free-disk floor
    stopped a copy being made."""

    on_disk: dict[str, int] = field(default_factory=dict)
    missing_attachments: int = 0
    missing_viewed: int = 0
    low_disk: bool = False


def _look(
    data_dir: Path, rows: Iterable[Mapping[str, Any] | aiosqlite.Row]
) -> tuple[dict[tuple[str, int], None], dict[tuple[str, int], set[int]]]:
    """The copies missing among ``rows``: image copies by ``(blob, dim)``,
    and by ``(blob, dim)`` the pages of a set its rows name that are not
    there. Hits are touched (a set by ``touch_set``)."""
    images: dict[tuple[str, int], None] = {}
    lacking: dict[tuple[str, int], set[int]] = {}
    touched: set[tuple[str, int]] = set()
    for row in rows:
        try:
            path = row_copy(data_dir, row)
        except ValueError:
            continue
        key = (_field(row, "v_blob"), _field(row, "copy_dim"))
        if _field(row, "source_id") is None:
            if path is None:
                images[key] = None
            continue
        if path is None:
            lacking.setdefault(key, set()).add(_field(row, "page"))
        elif key not in touched:
            touched.add(key)
            with contextlib.suppress(OSError):
                touch_set(data_dir, *key)
    return images, lacking


def _measure(data_dir: Path, rows: Iterable[Mapping[str, Any] | aiosqlite.Row]) -> Remade:
    result = Remade()
    lacking: set[str] = set()
    for row in rows:
        try:
            path = row_copy(data_dir, row)
            size = path.stat().st_size if path is not None else 0
        except (ValueError, OSError):
            size = 0
        result.on_disk[row["id"]] = size
        if size:
            continue
        if _field(row, "origin") == attachments.TOOL_ORIGIN:
            result.missing_viewed += 1
        else:
            lacking.add(_field(row, "source_id") or row["id"])
    result.missing_attachments = len(lacking)
    return result


async def ensure_pages(
    app: FastAPI,
    uid: str,
    blob_id: str,
    dim: int,
    numbers: Iterable[int],
    *,
    budget_pages: int,
    project_id: str | None = None,
) -> int | None:
    """Pages ``numbers`` of the blob's PDF at ``dim``: those missing rendered
    in one ``pages``-mode run — whatever the file's length; a page past the
    end is skipped — and installed without claiming the set complete
    (``install_pages``). The worker's budget is ``budget_pages``'s. One task
    per blob, size and page list, run to its end even when every caller
    leaves; under the person's decode gate, then the app-wide render gate,
    where pages that appeared meanwhile are not rendered again. Returns the
    document's page count when the worker ran, else None. Raises
    ``pdf.PdfRefused``, ``pdf.PdfWorkerFailed`` and ``OSError``."""
    wanted = tuple(sorted(set(numbers)))
    if not wanted:
        return None
    return await gates.shared(
        app.state,
        ("copy-pdf", blob_id, dim, "pages", wanted),
        functools.partial(
            _render_pages, app, uid, blob_id, dim, wanted, budget_pages, project_id
        ),
        projects=[project_id],
    )


async def _render_pages(
    app: FastAPI,
    uid: str,
    blob_id: str,
    dim: int,
    wanted: tuple[int, ...],
    budget_pages: int,
    project_id: str | None,
) -> int | None:
    data_dir = app.state.settings.data_dir
    async with gates.decode_gate(app, uid), gates.render_gate(app):
        there = await asyncio.to_thread(pages_there, data_dir, blob_id, dim, wanted)
        missing = [number for number in wanted if number not in there]
        if not missing:
            return None
        scratch = await asyncio.to_thread(new_scratch, data_dir, blob_id)
        try:
            _, total = await pdf.render_file_pages(
                filestore.blob_path(data_dir, blob_id),
                scratch,
                max_dim=dim,
                numbers=missing,
                cpu_s=pdf.cpu_budget(budget_pages),
                wall_s=pdf.wall_budget(budget_pages),
                project_id=filestore.sealing(project_id),
            )
            await asyncio.to_thread(install_pages, data_dir, blob_id, dim, scratch, total)
        finally:
            await asyncio.to_thread(filestore._remove, scratch)
    return total


async def remake(
    app: FastAPI,
    uid: str,
    rows: Iterable[Mapping[str, Any] | aiosqlite.Row],
    *,
    min_free_bytes: int,
    stop: asyncio.Event | None = None,
) -> Remade:
    """Make again the copies ``rows`` (image rows of project files: top-level
    images and pages) send, at each ROW's ``copy_dim``: an image through
    ``ensure_image``, a PDF's missing pages — exactly those its rows name —
    through ``ensure_pages`` (a newer pdfium counting the file differently
    never refuses the pages a chat was sent), with the budget of the highest
    page cap, since the cap in force when they were made isn't kept. Blob by
    blob, under the gates, each after the free-disk floor with room for it;
    ``stop`` set skips the rest. Failures are logged by id and swallowed: a
    picture that can't be made is sent as a note. Never writes the
    database."""
    state = app.state
    data_dir = state.settings.data_dir
    listed = list(rows)
    images, sets = await asyncio.to_thread(_look, data_dir, listed)
    owner = {_field(row, "v_blob"): _field(row, "v_project") for row in listed}
    low_disk = False
    work: list[tuple[str, int, list[int] | None]] = [(b, d, None) for b, d in images]
    work += [(b, d, sorted(numbers)) for (b, d), numbers in sets.items()]
    for blob_id, dim, numbers in work:
        if stop is not None and stop.is_set():
            break
        extra = COPY_IMAGE_EXTRA if numbers is None else len(numbers) * PAGE_EXTRA
        if not filestore.disk_ok(data_dir, state.store_uploads, min_free_bytes, extra=extra):
            low_disk = True
            continue
        try:
            if numbers is None:
                await ensure_image(app, uid, blob_id, dim, owner.get(blob_id))
            else:
                await ensure_pages(
                    app,
                    uid,
                    blob_id,
                    dim,
                    numbers,
                    budget_pages=max(len(numbers), limits.BOUNDS["pdf_max_pages"][2]),
                    project_id=owner.get(blob_id),
                )
        except Exception as exc:  # noqa: BLE001 — a copy that can't be made is a note
            logger.warning(
                "attachment copy not remade blob=%s dim=%d (%s)", blob_id, dim, type(exc).__name__
            )
    result = await asyncio.to_thread(_measure, data_dir, listed)
    result.low_disk = low_disk
    if work:
        logger.info(
            "attachment copies remade uid=%s asked=%d missing=%d",
            uid,
            len(work),
            result.missing_attachments + result.missing_viewed,
        )
    return result


# --- the janitor -----------------------------------------------------------------

_WANTED = (
    "SELECT DISTINCT v.blob_id, a.copy_dim, a.kind FROM attachments a"
    " JOIN project_file_versions v ON v.owner_uid = a.user_uid AND v.id = a.version_id"
    " WHERE a.copy_dim IS NOT NULL AND a.source_id IS NULL"
)


def measure(data_dir: Path) -> int:
    return filestore._tree_bytes(copies_root(data_dir))


def _prune(data_dir: Path, wanted: set[tuple[str, str]], now: float) -> tuple[dict[str, int], int]:
    count = size = 0
    root = copies_root(data_dir)
    for blob_dir in filestore._listing(root):
        if not filestore.is_id(blob_dir.name) or blob_dir.is_symlink() or not blob_dir.is_dir():
            size += filestore._item_bytes(blob_dir)
            filestore._remove(blob_dir)
            count += 1
            continue
        for item in filestore._listing(blob_dir):
            name = item.name
            if name.startswith(".tmp-"):
                if now - filestore._mtime(item, now) <= filestore.PART_TTL_S:
                    continue
                aside = item
            elif name.startswith(("image-", "pdf-")):
                key = name.split(".", 1)[0] if name.startswith("image-") else name
                if (blob_dir.name, key) in wanted:
                    continue
                if now - filestore._last_used(item, now) <= COPY_GRACE_S:
                    continue
                aside = blob_dir / f".tmp-{filestore.new_id()}"
                try:
                    os.rename(item, aside)
                except FileNotFoundError:
                    continue
            else:
                continue
            item_size = filestore._item_bytes(aside)
            count += 1
            size += item_size
            try:
                filestore._remove(aside)
            except OSError:
                logger.warning("attachment copies janitor: a copy could not be removed")
        with contextlib.suppress(OSError):
            blob_dir.rmdir()
    return attachments.removed(count, size), measure(data_dir)


async def sweep(
    conn: aiosqlite.Connection, data_dir: Path, state: dict[str, Any]
) -> dict[str, dict[str, int]]:
    """The attachment copies: at the top, anything but a blob directory;
    in a blob's directory, scratch older than ``filestore.PART_TTL_S`` and
    every copy no attachment row references once unused for
    ``COPY_GRACE_S`` (an image by its mtime, a set by its ``meta.json``'s)
    — renamed aside, then removed — and the directory itself once empty.
    Records ``state["copies_bytes"]``. Only reads the database. Returns
    ``{copies_removed}`` as ``attachments.removed(count, bytes)``."""
    async with conn.execute(_WANTED) as cursor:
        rows = await cursor.fetchall()
    wanted = {
        (blob_id, f"{'image' if kind == 'image' else 'pdf'}-{dim}")
        for blob_id, dim, kind in rows
        if isinstance(dim, int)
    }
    removed, total = await asyncio.to_thread(_prune, data_dir, wanted, time.time())
    state["copies_bytes"] = total
    if removed["count"]:
        logger.info("attachment copies janitor: %d unused copy item(s) removed", removed["count"])
    return {"copies_removed": removed}
