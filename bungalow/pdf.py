"""PDF → page images (M8.6), in a child process. pdfium is a large native
parser fed untrusted bytes, so it never runs in the app's process: the
worker (``bungalow.pdfworker``) gets an address-space and CPU limit and a
wall-clock timeout, and a crash, a hang or a bomb costs one upload. The
parent only moves bytes: the PDF into a temp dir, the PNGs back out — or,
for a project file's preview (``render_file_first``) and chosen pages of it
(``render_file_pages``), the stored file read by path and the pages written
straight into a cache directory."""

import asyncio
import functools
import json
import logging
import math
import resource
import shutil
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

logger = logging.getLogger("bungalow.pdf")

# Renders in flight across ALL users (the per-user gate is the route's):
# each holds a child process and, briefly, every page's bytes in the app.
RENDER_CONCURRENCY = 2
# The page cap (pages past it are refused before any rendering) is the
# caller's: the env default is Settings.pdf_max_pages, the admin override
# bungalow.limits — one number, read per upload, never a constant here.
# The worker's budget: address space (pdfium + Pillow + one page bitmap at
# 2048 px ≈ 13 MB; the cap leaves room for a busy page), CPU seconds, and
# wall-clock for the whole document. M8.11: the CPU budget follows the
# page cap in force — RENDER_CPU_PER_PAGE_S per allowed page, at least
# RENDER_CPU_SECONDS — measured at 2048 px on one deployment: a 20-page
# 300 dpi scan ~7.5 CPU s, 64 pages of dense text ~7, 200 plain pages ~9,
# 200 pages of dense text or 64 of heavy vector art past 20; so the 4 GiB
# deployment's 64-page ceiling gets 20 s and the 200-page hard cap 60,
# while a 1 KB shading bomb (which used to pin a render slot for the whole
# minute) is killed at 20. The wall clock is twice the CPU budget: a
# killed child is reported as such, not as a timeout, unless the host is
# so loaded the child gets under half a core.
RENDER_MEMORY_BYTES = 512 * 1024 * 1024
RENDER_CPU_SECONDS = 20
RENDER_CPU_PER_PAGE_S = 0.3
# A wall-clock override, for tests; None derives it from the page cap.
RENDER_TIMEOUT_S: float | None = None


def cpu_budget(max_pages: int) -> int:
    return max(RENDER_CPU_SECONDS, math.ceil(max_pages * RENDER_CPU_PER_PAGE_S))


def wall_budget(max_pages: int) -> float:
    return RENDER_TIMEOUT_S if RENDER_TIMEOUT_S is not None else 2.0 * cpu_budget(max_pages)

RefusalCode = Literal["encrypted", "too_many_pages", "unreadable"]
# strict: refuse past the page cap (attachments); first: render the first
# max_pages pages whatever the length (project file previews); pages: these
# pages only, whatever the length (the pictures a tool shows, remakes).
WorkerMode = Literal["strict", "first", "pages"]


@dataclass(frozen=True, slots=True)
class RenderedPage:
    data: bytes
    mime: Literal["image/png", "image/jpeg"]
    extension: Literal["png", "jpg"]


class PdfRefused(Exception):
    """The document was not rendered: ``code`` says why, ``pages`` how many
    pages the worker counted (0 when it could not open the file)."""

    def __init__(self, code: RefusalCode, pages: int = 0) -> None:
        super().__init__(code)
        self.code: RefusalCode = code
        self.pages = pages


class PdfWorkerFailed(Exception):
    """The worker gave no verdict of its own: a timeout, a kill by its
    limits, a crash, or output that is not a verdict."""


def _limit_child(cpu_seconds: int) -> None:
    resource.setrlimit(resource.RLIMIT_AS, (RENDER_MEMORY_BYTES, RENDER_MEMORY_BYTES))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def sealed_job(source: Path, project_id: str | None, pages: int) -> bytes:
    """The child's stdin: empty for a plain file; for a sealed one the
    source's file key and one fresh (salt, key) per page it may write —
    never the project key."""
    if project_id is None:
        return b""
    from bungalow import blobcrypt, keyring

    project_key = keyring.key_for(project_id)
    page_keys = [blobcrypt.new_file_key(project_id, project_key) for _ in range(pages)]
    return json.dumps(
        {
            "project": project_id,
            "source": blobcrypt.key_of(source, project_id, project_key).hex(),
            "pages": [[salt.hex(), key.hex()] for salt, key in page_keys],
        }
    ).encode()


def worker_argv(
    source: Path,
    out_dir: Path,
    max_dim: int,
    max_pages: int,
    mode: WorkerMode = "strict",
    max_bytes: int | None = None,
    pages: Sequence[int] | None = None,
) -> list[str]:
    """The child's command line; tests swap it for a stand-in."""
    argv = [
        sys.executable,
        "-m",
        "bungalow.pdfworker",
        str(source),
        str(out_dir),
        str(max_dim),
        str(max_pages),
    ]
    if mode == "strict":
        return argv
    if mode == "pages":
        return [*argv, mode, ",".join(str(number) for number in pages or ())]
    return [*argv, mode] if max_bytes is None else [*argv, mode, str(max_bytes)]


async def run_worker(
    source: Path,
    out_dir: Path,
    *,
    max_dim: int,
    max_pages: int,
    mode: WorkerMode,
    cpu_s: int,
    wall_s: float,
    max_bytes: int | None = None,
    pages: Sequence[int] | None = None,
    project_id: str | None = None,
) -> dict[str, object]:
    """Run the worker over ``source`` into ``out_dir`` and return its
    verdict; with ``project_id`` the source is sealed for it and so is every
    page written. Raises ``PdfRefused`` for the worker's own refusals and
    ``PdfWorkerFailed`` for everything else; a cancel kills the child."""
    job = sealed_job(source, project_id, max_pages)
    process = await asyncio.create_subprocess_exec(
        *worker_argv(source, out_dir, max_dim, max_pages, mode, max_bytes, pages),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        preexec_fn=functools.partial(_limit_child, cpu_s),
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(job), wall_s)
    except TimeoutError:
        process.kill()
        await process.wait()
        logger.warning("pdf render timed out after %.0fs", wall_s)
        raise PdfWorkerFailed("timeout") from None
    except asyncio.CancelledError:
        process.kill()
        await process.wait()
        raise
    if process.returncode != 0:
        logger.warning("pdf worker exited %s", process.returncode)
        raise PdfWorkerFailed(f"exit {process.returncode}")
    try:
        verdict = json.loads(stdout.decode("utf-8").strip().splitlines()[-1])
    except (ValueError, IndexError, UnicodeDecodeError):
        raise PdfWorkerFailed("malformed output") from None
    if not isinstance(verdict, dict):
        raise PdfWorkerFailed("malformed output")
    if "error" in verdict:
        code = verdict["error"]
        if code not in ("encrypted", "too_many_pages", "unreadable"):
            raise PdfWorkerFailed("malformed output")
        raise PdfRefused(code, _count(verdict.get("pages", 0)))
    return verdict


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PdfWorkerFailed("malformed output")
    return value


async def render_pages(
    data: bytes,
    *,
    max_dim: int,
    max_pages: int,
    timeout_s: float | None = None,
) -> list[RenderedPage]:
    """One rendered page per page, in order — PNG for a light page, JPEG for
    a heavy one (the worker decides). Raises ``PdfRefused``; every worker
    failure that is not one of its own verdicts — a kill by the limits, a
    timeout, a crash, malformed output — is ``unreadable``. The timeout
    defaults to ``RENDER_TIMEOUT_S`` read at call time (tests lower it)."""
    if timeout_s is None:
        timeout_s = wall_budget(max_pages)
    with tempfile.TemporaryDirectory(prefix="bungalow-pdf-") as tmp:
        root = Path(tmp)
        source = root / "in.pdf"
        out_dir = root / "pages"
        out_dir.mkdir()
        source.write_bytes(data)
        try:
            verdict = await run_worker(
                source,
                out_dir,
                max_dim=max_dim,
                max_pages=max_pages,
                mode="strict",
                cpu_s=cpu_budget(max_pages),
                wall_s=timeout_s,
            )
            pages = _count(verdict.get("pages"))
        except PdfWorkerFailed:
            raise PdfRefused("unreadable") from None
        files = sorted(out_dir.glob("page-*.*"))
        if len(files) != pages or pages == 0:
            raise PdfRefused("unreadable")
        return [
            RenderedPage(
                path.read_bytes(),
                "image/jpeg" if path.suffix == ".jpg" else "image/png",
                "jpg" if path.suffix == ".jpg" else "png",
            )
            for path in files
        ]


async def render_sealed(
    source: Path,
    out_dir: Path,
    *,
    max_dim: int,
    max_pages: int,
    project_id: str,
    timeout_s: float | None = None,
) -> list[tuple[Path, int]]:
    """``render_pages`` for a file sealed for ``project_id``: the worker
    reads it in place and seals every page into ``out_dir``; ``[(page,
    plaintext bytes)]`` in order. The same refusals."""
    from bungalow import blobcrypt

    try:
        verdict = await run_worker(
            source,
            out_dir,
            max_dim=max_dim,
            max_pages=max_pages,
            mode="strict",
            cpu_s=cpu_budget(max_pages),
            wall_s=timeout_s if timeout_s is not None else wall_budget(max_pages),
            project_id=project_id,
        )
        pages = _count(verdict.get("pages"))
    except PdfWorkerFailed:
        raise PdfRefused("unreadable") from None
    files = sorted(out_dir.glob("page-*.*"))
    if len(files) != pages or pages == 0:
        raise PdfRefused("unreadable")
    return [(path, blobcrypt.file_size(path, project_id)) for path in files]


async def render_file_first(
    source: Path,
    out_dir: Path,
    *,
    max_dim: int,
    max_pages: int,
    max_bytes: int | None = None,
    cpu_s: int | None = None,
    wall_s: float | None = None,
    project_id: str | None = None,
) -> tuple[int, int]:
    """Render the first ``max_pages`` pages of the PDF at ``source`` into
    ``out_dir`` as ``page-NNNN.png``/``.jpg`` — stopping after the page that
    takes them past ``max_bytes``, when given: ``(rendered, total)``. The
    budget defaults to ``max_pages``'s. The worker reads the file by path —
    nothing is copied. Raises ``PdfRefused`` (encrypted, unreadable) or
    ``PdfWorkerFailed``."""
    verdict = await run_worker(
        source,
        out_dir,
        max_dim=max_dim,
        max_pages=max_pages,
        mode="first",
        cpu_s=cpu_s if cpu_s is not None else cpu_budget(max_pages),
        wall_s=wall_s if wall_s is not None else wall_budget(max_pages),
        max_bytes=max_bytes,
        project_id=project_id,
    )
    rendered, total = _count(verdict.get("pages")), _count(verdict.get("total"))
    if rendered == 0 or total < rendered or len(list(out_dir.glob("page-*.*"))) != rendered:
        raise PdfWorkerFailed("malformed output")
    return rendered, total


async def render_file_pages(
    source: Path,
    out_dir: Path,
    *,
    max_dim: int,
    numbers: Sequence[int],
    cpu_s: int,
    wall_s: float,
    project_id: str | None = None,
) -> tuple[list[int], int]:
    """Render pages ``numbers`` (1-based, ascending, distinct) of the PDF at
    ``source`` into ``out_dir``, each as ``page-NNNN`` under its own number,
    whatever the document's length — a page past the end is skipped:
    ``(numbers written, total)``. Raises ``PdfRefused`` (encrypted,
    unreadable) or ``PdfWorkerFailed``."""
    wanted = sorted(set(numbers))
    if not wanted or wanted[0] < 1:
        raise ValueError("no pages to render")
    verdict = await run_worker(
        source,
        out_dir,
        max_dim=max_dim,
        max_pages=len(wanted),
        mode="pages",
        cpu_s=cpu_s,
        wall_s=wall_s,
        pages=wanted,
        project_id=project_id,
    )
    written, total = verdict.get("pages"), _count(verdict.get("total"))
    if not isinstance(written, list) or any(
        isinstance(n, bool) or not isinstance(n, int) or n not in wanted or n > total
        for n in written
    ):
        raise PdfWorkerFailed("malformed output")
    found = {int(path.stem.removeprefix("page-")) for path in out_dir.glob("page-*.*")}
    if found != set(written) or written != [n for n in wanted if n <= total]:
        raise PdfWorkerFailed("malformed output")
    return list(written), total


def cleanup(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
