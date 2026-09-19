"""The PDF page renderer, run as a child process by ``bungalow.pdf``:
``python -m bungalow.pdfworker IN.pdf OUT_DIR MAX_DIM MAX_PAGES``. Opens the
file with pdfium, refuses an encrypted document or one past the page cap
before rendering anything, then writes ``page-NNNN.png`` (or ``.jpg``) per
page with the long side at ``MAX_DIM`` pixels — PNG, or JPEG (quality 85)
when the PNG would exceed ``JPEG_THRESHOLD``: a text page stays a small,
sharp PNG, a scan or a photo page becomes a JPEG a fraction of the size
(these bytes are re-sent on every later turn). Form fields are drawn with
their values (``init_forms``). One JSON line on stdout: ``{"pages": n}``
on success, ``{"error": "encrypted" | "too_many_pages" | "unreadable",
"pages": n}`` otherwise. Exits non-zero on anything unexpected — the parent
treats every failure the same way (``PdfRefused("unreadable")``). Nothing
here logs or prints file content. The parent applies the resource limits
and the wall-clock timeout; this module only renders."""

import io
import json
import sys
from pathlib import Path

JPEG_THRESHOLD = 300 * 1024


def main(argv: list[str]) -> int:
    source, out_dir, max_dim, max_pages = Path(argv[1]), Path(argv[2]), int(argv[3]), int(argv[4])
    import pypdfium2 as pdfium

    try:
        document = pdfium.PdfDocument(source)
    except pdfium.PdfiumError as exc:
        code = "encrypted" if "password" in str(exc).lower() else "unreadable"
        print(json.dumps({"error": code, "pages": 0}))
        return 0
    pages = len(document)  # a page-less file fails at open; the parent guards a zero anyway
    if pages > max_pages:
        print(json.dumps({"error": "too_many_pages", "pages": pages}))
        return 0
    try:
        document.init_forms()  # without it may_draw_forms is inert: filled fields render blank
    except pdfium.PdfiumError:
        pass
    for index in range(pages):
        page = document[index]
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
        (out_dir / f"page-{index + 1:04d}.{suffix}").write_bytes(buffer.getvalue())
        image.close()
        page.close()
    document.close()
    print(json.dumps({"pages": pages}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
