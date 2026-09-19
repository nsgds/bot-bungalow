"""PDF → page images (M8.6), in a child process. pdfium is a large native
parser fed untrusted bytes, so it never runs in the app's process: the
worker (``bungalow.pdfworker``) gets an address-space and CPU limit and a
wall-clock timeout, and a crash, a hang or a bomb costs one upload. The
parent only moves bytes: the PDF into a temp dir, the PNGs back out."""

import asyncio
import functools
import json
import logging
import math
import resource
import shutil
import sys
import tempfile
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


def _limit_child(cpu_seconds: int) -> None:
    resource.setrlimit(resource.RLIMIT_AS, (RENDER_MEMORY_BYTES, RENDER_MEMORY_BYTES))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))


def worker_argv(source: Path, out_dir: Path, max_dim: int, max_pages: int) -> list[str]:
    """The child's command line; tests swap it for a stand-in."""
    return [
        sys.executable,
        "-m",
        "bungalow.pdfworker",
        str(source),
        str(out_dir),
        str(max_dim),
        str(max_pages),
    ]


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
        process = await asyncio.create_subprocess_exec(
            *worker_argv(source, out_dir, max_dim, max_pages),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            preexec_fn=functools.partial(_limit_child, cpu_budget(max_pages)),
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout_s)
        except TimeoutError:
            process.kill()
            await process.wait()
            logger.warning("pdf render timed out after %.0fs", timeout_s)
            raise PdfRefused("unreadable") from None
        except asyncio.CancelledError:
            process.kill()
            await process.wait()
            raise
        if process.returncode != 0:
            logger.warning("pdf worker exited %s", process.returncode)
            raise PdfRefused("unreadable")
        try:
            verdict = json.loads(stdout.decode("utf-8").strip().splitlines()[-1])
        except (ValueError, IndexError, UnicodeDecodeError):
            raise PdfRefused("unreadable") from None
        if "error" in verdict:
            raise PdfRefused(verdict["error"], int(verdict.get("pages", 0)))
        pages = int(verdict["pages"])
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


def cleanup(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
