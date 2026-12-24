"""The PDF page renderer, run as a child process by ``bungalow.pdf``:
``python -m bungalow.pdfworker IN.pdf OUT_DIR MAX_DIM MAX_PAGES [MODE [MAX_BYTES | PAGES]]``.
Opens the file with pdfium and refuses an encrypted document before
rendering anything, then writes ``page-NNNN.png`` (or ``.jpg``) per page
with the long side at ``MAX_DIM`` pixels — PNG, or JPEG (quality 85) when
the PNG would exceed ``JPEG_THRESHOLD``: a text page stays a small, sharp
PNG, a scan or a photo page becomes a JPEG a fraction of the size (these
bytes are re-sent on every later turn). Form fields are drawn with their
values (``init_forms``). ``MODE`` is ``strict`` (the default: a document
past the page cap is refused before any page renders) or ``first`` (the
project file preview: the first ``MAX_PAGES`` pages render, whatever the
length, and when ``MAX_BYTES`` is given the pages stop after the one that
takes what is written past it) or ``pages`` (these pages only: ``PAGES`` is
a comma-separated list of 1-based numbers, at most ``MAX_PAGES`` of them,
each written under its own number; a page past the end is skipped). One
JSON line on stdout: ``{"pages": n}`` on success — ``{"pages": rendered,
"total": n}`` in ``first`` mode, ``{"pages": [numbers written], "total":
n}`` in ``pages`` mode — and ``{"error": "encrypted" | "too_many_pages" |
"unreadable", "pages": n}`` otherwise.
Exits non-zero on anything unexpected, which the parent reports as a worker
failure (``pdf.PdfWorkerFailed``). Nothing here logs or prints file
content. The parent applies the resource limits and the wall-clock timeout;
this module only renders. For a sealed source the parent writes, on stdin,
the source's file key and a fresh (salt, key) for each page it may write;
the child never holds a project key."""

import io
import json
import sys
from pathlib import Path

JPEG_THRESHOLD = 300 * 1024


class _Sealer:
    """Where pages go: plain files, or each sealed under its own key from the job."""

    def __init__(self, job: dict[str, object] | None) -> None:
        self.project = job["project"] if job else None
        self.keys = [(bytes.fromhex(s), bytes.fromhex(k)) for s, k in job["pages"]] if job else []

    def write(self, path: Path, data: bytes) -> None:
        if self.project is None:
            path.write_bytes(data)
            return
        from bungalow import blobcrypt

        salt, key = self.keys.pop(0)
        blobcrypt.write_bytes(path, self.project, data, salt=salt, file_key=key)


def _write_page(document: object, index: int, out_dir: Path, max_dim: int, sealer: _Sealer) -> int:
    """Page ``index`` (0-based) as ``page-NNNN`` under its 1-based number;
    returns the bytes written."""
    page = document[index]  # type: ignore[index]
    width, height = page.get_size()  # points (pdfium substitutes Letter for a bad box)
    scale = max_dim / max(width, height, 1.0)
    bitmap = page.render(scale=scale, draw_annots=True, may_draw_forms=True)
    image = bitmap.to_pil()
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    if buffer.tell() > JPEG_THRESHOLD:
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=85, optimize=True)
        suffix = "jpg"
    else:
        suffix = "png"
    data = buffer.getvalue()
    sealer.write(out_dir / f"page-{index + 1:04d}.{suffix}", data)
    image.close()
    page.close()
    return len(data)


def _page_list(raw: str, most: int) -> list[int] | None:
    try:
        numbers = sorted({int(item) for item in raw.split(",")})
    except ValueError:
        return None
    if not numbers or numbers[0] < 1 or len(numbers) > most:
        return None
    return numbers


def main(argv: list[str]) -> int:
    source, out_dir, max_dim, max_pages = Path(argv[1]), Path(argv[2]), int(argv[3]), int(argv[4])
    mode = argv[5] if len(argv) > 5 else "strict"
    extra = argv[6] if len(argv) > 6 else None
    if mode not in ("strict", "first", "pages") or (extra is not None and mode == "strict"):
        return 2
    max_bytes = int(extra) if extra is not None and mode == "first" else None
    wanted: list[int] | None = None
    if mode == "pages":
        wanted = _page_list(extra or "", max_pages)
        if wanted is None:
            return 2
    raw = sys.stdin.buffer.read()
    job = json.loads(raw) if raw else None
    sealer = _Sealer(job)
    import pypdfium2 as pdfium

    opened: object = source
    if job is not None:
        from bungalow import blobcrypt

        opened = blobcrypt.open_file(source, job["project"], file_key=bytes.fromhex(job["source"]))
    try:
        document = pdfium.PdfDocument(opened)
    except pdfium.PdfiumError as exc:
        code = "encrypted" if "password" in str(exc).lower() else "unreadable"
        print(json.dumps({"error": code, "pages": 0}))
        return 0
    pages = len(document)  # a page-less file fails at open; the parent guards a zero anyway
    if mode == "strict" and pages > max_pages:
        print(json.dumps({"error": "too_many_pages", "pages": pages}))
        return 0
    try:
        document.init_forms()  # without it may_draw_forms is inert: filled fields render blank
    except pdfium.PdfiumError:
        pass
    if wanted is not None:
        written_pages = [number for number in wanted if number <= pages]
        for number in written_pages:
            _write_page(document, number - 1, out_dir, max_dim, sealer)
        document.close()
        print(json.dumps({"pages": written_pages, "total": pages}))
        return 0
    rendered = written = 0
    for index in range(min(pages, max_pages)):
        written += _write_page(document, index, out_dir, max_dim, sealer)
        rendered += 1
        if max_bytes is not None and written > max_bytes:
            break
    document.close()
    print(json.dumps({"pages": pages} if mode == "strict" else {"pages": rendered, "total": pages}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
