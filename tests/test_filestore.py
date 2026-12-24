"""M9.2a: the pure and synchronous halves of ``bungalow.filestore`` — the
name rules, the streamed sink's text detection and checkpoint, every row of
the classifier, the path resolvers and file modes, the disk reckoning, and
the release of versions and blobs against a real schema."""

import codecs
import gzip
import hashlib
import io
import os
import stat
import tarfile
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

import aiosqlite
import pytest
from conftest import png_bytes
from PIL import Image

from bungalow import attachments, filestore
from bungalow.db import connect, run_migrations
from bungalow.filestore import InvalidName, StreamSink, UploadSlot

HEX = "0123456789abcdef" * 2


def reason(raw: str) -> str:
    with pytest.raises(InvalidName) as caught:
        filestore.clean_name(raw)
    return caught.value.reason


# --- names -------------------------------------------------------------------


def test_clean_name_drops_controls_and_normalises() -> None:
    assert filestore.clean_name("  a\tb\r\nc\u2028d\u2029e\x7f\x85.txt ") == "abcde.txt"
    # Bidi controls would reorder the displayed extension; U+FEFF is a stray BOM.
    assert filestore.clean_name("\u202egpj.exe\ufeff") == "gpj.exe"
    decomposed = "cafe\u0301.md"
    assert filestore.clean_name(decomposed) == "caf\u00e9.md"
    # A dropped control between a base and its mark still yields NFC.
    assert filestore.clean_name("e\x00\u0301") == "\u00e9"
    # ZWJ stays in the displayed name: emoji sequences need it.
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467.png"
    assert filestore.clean_name(family) == family


def test_clean_name_refuses_rather_than_truncates() -> None:
    assert filestore.clean_name("x" * 255) == "x" * 255
    assert reason("x" * 256) == "too_long"
    assert reason("") == "empty"
    assert reason(" \t\u202e ") == "empty"
    assert reason(".") == "dot"
    assert reason("..") == "dot"
    assert filestore.clean_name("...") == "..."
    assert reason("a/b") == "slash"
    assert reason("a\\b") == "slash"
    assert reason("bad\ud800name") == "bad_character"


def test_name_key_folds_what_looks_the_same() -> None:
    key = filestore.name_key
    assert key("Stra\u00dfe.txt") == key("STRASSE.TXT") == key("strasse.txt")
    assert key("caf\u00e9") == key("cafe\u0301")
    assert key("notes.md") == key("notes\u200b.md") == key("no\u2060tes.md")
    assert key("notes.md") == key("notes\ufe0f.md")  # a variation selector
    assert key("\uff21\uff22.txt") == key("ab.txt")  # fullwidth
    assert key("notes.md") != key("notes2.md")
    # Every default-ignorable code point, not only the format characters:
    # the grapheme joiner, Khmer inherent vowels, unassigned ones in the
    # ignorable blocks, and the whole tag and variation-selector plane.
    for ignorable in (
        "\u034f",
        "\u17b4",
        "\u17b5",
        "\u2065",
        "\ufff0",
        "\ufff8",
        "\U000e0000",
        "\U000e0080",
        "\U000e0fff",
    ):
        assert key(f"report{ignorable}.pdf") == key("report.pdf"), hex(ord(ignorable))
    assert key("caf\u00e9 \u2800 x") != key("caf\u00e9 x")  # a blank among letters stays
    for invisible in (
        "\u200b",
        "\u2060\ufe0f",
        "\u3164",
        "\u200b \u200b",
        "\u034f",
        "\u2800",
        "\u2800 \u2800",
        "\u0301\u0308",
        "\u20dd",
    ):
        with pytest.raises(InvalidName) as caught:
            key(invisible)
        assert caught.value.reason == "invisible", invisible
    # A spacing accent draws a glyph, though NFKC splits it into a space
    # and a combining mark.
    for accent in ("\u00a8", "\u00b4", "\u00af", "\u02dc", "\u203e", "\uffe3", "\u309b"):
        assert key(accent), hex(ord(accent))
    assert key("\u00b4\u00b4") != key("\u00b4")


def test_keep_both_name() -> None:
    taken = {filestore.name_key(n) for n in ("notes.md", "notes (2).md")}
    assert filestore.keep_both_name("notes.md", "file", taken) == "notes (3).md"
    assert filestore.keep_both_name(".env", "file", set()) == ".env (2)"
    assert filestore.keep_both_name("a.tar.gz", "file", set()) == "a.tar (2).gz"
    assert filestore.keep_both_name("v1.2", "folder", set()) == "v1.2 (2)"
    # The key decides what is taken, not the spelling.
    assert filestore.keep_both_name("Notes.MD", "file", taken) == "Notes (3).MD"
    long = "x" * 250 + ".txt"
    kept = filestore.keep_both_name(long, "file", set())
    assert len(kept) == 255 and kept.endswith("x (2).txt")
    # An extension too long to keep numbers the whole name instead.
    weird = "a." + "y" * 252
    assert filestore.keep_both_name(weird, "file", set()).endswith(" (2)")
    every = {filestore.name_key(f"f ({n})") for n in range(2, 1000)}
    with pytest.raises(InvalidName) as caught:
        filestore.keep_both_name("f", "folder", every)
    assert caught.value.reason == "no_free_name"


def test_has_surrogate() -> None:
    assert filestore.has_surrogate("a\udfffb")
    assert not filestore.has_surrogate("a\U0001f600b")


# --- the sink ----------------------------------------------------------------


def sink_of(tmp_path: Path, *chunks: bytes) -> StreamSink:
    sink = StreamSink(tmp_path / "incoming" / f"{filestore.new_id()}.part")
    for chunk in chunks:
        sink.write(chunk)
    sink.close()
    return sink


TEXT = "h\u00e9llo w\u00f6rld \U0001f600"


@pytest.mark.parametrize(
    ("data", "encoding"),
    [
        (TEXT.encode("utf-8"), "utf-8"),
        (codecs.BOM_UTF8 + TEXT.encode("utf-8"), "utf-8-bom"),
        (codecs.BOM_UTF16_LE + TEXT.encode("utf-16-le"), "utf-16"),
        (codecs.BOM_UTF16_BE + TEXT.encode("utf-16-be"), "utf-16"),
        (codecs.BOM_UTF32_LE + TEXT.encode("utf-32-le"), "utf-32"),
        (codecs.BOM_UTF32_BE + TEXT.encode("utf-32-be"), "utf-32"),
    ],
)
def test_the_sink_reads_text_in_each_encoding_byte_by_byte(
    tmp_path: Path, data: bytes, encoding: str
) -> None:
    # One byte per write: every multi-byte sequence and the BOM itself split.
    sink = sink_of(tmp_path, *(data[i : i + 1] for i in range(len(data))))
    assert (sink.text_ok, sink.text_encoding, sink.text_chars) == (True, encoding, len(TEXT))
    whole = sink_of(tmp_path, data)
    assert (whole.text_ok, whole.text_encoding, whole.text_chars) == (True, encoding, len(TEXT))


def test_the_sink_refuses_nul_and_a_truncated_sequence(tmp_path: Path) -> None:
    assert not sink_of(tmp_path, b"abc\x00def").text_ok
    assert not sink_of(tmp_path, b"abc", b"\xc3").text_ok  # fails only at the end
    assert not sink_of(tmp_path, b"caf\xe9").text_ok
    assert not sink_of(tmp_path, codecs.BOM_UTF16_LE + "a\x00".encode("utf-16-le")).text_ok
    empty = sink_of(tmp_path)
    assert (empty.text_ok, empty.text_encoding, empty.text_chars, empty.size) == (
        True,
        "utf-8",
        0,
        0,
    )
    bom_only = sink_of(tmp_path, codecs.BOM_UTF16_LE)
    assert (bom_only.text_ok, bom_only.text_encoding, bom_only.text_chars) == (True, "utf-16", 0)


def test_the_sink_counts_hashes_and_keeps_the_head(tmp_path: Path) -> None:
    data = os.urandom(filestore.HEAD_BYTES + 1000)
    sink = sink_of(tmp_path, data[:10], bytearray(data[10:]))
    assert sink.size == len(data)
    assert sink.sha256 == hashlib.sha256(data).hexdigest()
    assert sink.head == data[: filestore.HEAD_BYTES]
    part = next((tmp_path / "incoming").iterdir())
    assert part.read_bytes() == data
    with pytest.raises(ValueError):
        sink.write(b"more")  # closed


def test_checkpoint_syncs_and_drops_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(os, "fdatasync", lambda fd: calls.append(("fdatasync", fd)))
    monkeypatch.setattr(os, "posix_fadvise", lambda *args: calls.append(("fadvise", *args)))
    sink = StreamSink(tmp_path / "x.part")
    sink.write(b"x" * 100)
    assert sink.unsynced == 100
    sink.checkpoint()
    fd = sink._fd
    assert calls == [("fdatasync", fd), ("fadvise", fd, 0, 0, os.POSIX_FADV_DONTNEED)]
    assert sink.unsynced == 0
    sink.discard()
    sink.discard()  # idempotent


# --- classification ----------------------------------------------------------


def fake_app() -> Any:
    return SimpleNamespace(state=SimpleNamespace(decode_gates={}))


async def classify(tmp_path: Path, data: bytes, name: str = "file") -> filestore.Reader:
    sink = sink_of(tmp_path, data)
    part = tmp_path / "classify.part"
    part.write_bytes(data)
    reader = await filestore.classify(part, sink, name, app=fake_app(), uid="u")
    assert reader.reader in filestore.READERS
    assert reader.reader_note is None or reader.reader_note in filestore.READER_NOTES
    return reader


def zip_bytes() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", "<w/>")
    return buffer.getvalue()


def tar_bytes() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo("a.txt")
        info.size = 2
        archive.addfile(info, io.BytesIO(b"hi"))
    return buffer.getvalue()


async def test_classify_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    Reader = filestore.Reader
    assert await classify(tmp_path, b"%PDF-1.7\n%...") == Reader("pdf", format="PDF")
    assert await classify(tmp_path, png_bytes((6, 3))) == Reader(
        "image", format="PNG", image_width=6, image_height=3
    )
    heif = b"\x00\x00\x00\x18ftypheic" + b"\x00" * 16
    assert await classify(tmp_path, heif) == Reader("stored", "heif", "HEIF")
    assert await classify(tmp_path, b"# notes\n") == Reader(
        "text", format="Text", text_encoding="utf-8", text_chars=8
    )
    assert await classify(tmp_path, b"") == Reader(
        "text", format="Text", text_encoding="utf-8", text_chars=0
    )
    office = zip_bytes()
    assert await classify(tmp_path, office, "Report.DOCX") == Reader("stored", "office", "DOCX")
    assert await classify(tmp_path, office, "a.zip") == Reader("stored", "archive", "ZIP")
    assert await classify(tmp_path, gzip.compress(b"x")) == Reader("stored", "archive", "GZIP")
    assert await classify(tmp_path, tar_bytes()) == Reader("stored", "archive", "TAR")
    utf16 = "hello world".encode("utf-16-le")
    assert await classify(tmp_path, utf16) == Reader("stored", "utf16_no_bom")
    assert await classify(tmp_path, b"caf\xe9 au lait") == Reader("stored", "not_utf8")
    assert await classify(tmp_path, bytes(range(256))) == Reader("stored", "binary")
    # An image header past the pixel cap is stored, with its dimensions.
    monkeypatch.setattr(attachments, "MAX_IMAGE_PIXELS", 10)
    assert await classify(tmp_path, png_bytes((4, 4))) == Reader(
        "stored", "image_too_large", "PNG", image_width=4, image_height=4
    )
    # A corrupt image under the byte cap falls through to the byte rows.
    assert await classify(tmp_path, b"\x89PNG\r\n\x1a\n" + b"\x00" * 40) == Reader(
        "stored", "binary"
    )


async def test_pillow_never_sees_a_file_over_the_image_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = png_bytes((8, 8))
    monkeypatch.setattr(filestore, "IMAGE_READER_MAX_BYTES", len(image) - 1)
    opened: list[object] = []

    def record(path: object, *args: object, **kwargs: object) -> None:
        opened.append(path)
        raise OSError("not in this test")

    monkeypatch.setattr(Image, "open", record)
    assert await classify(tmp_path, image) == filestore.Reader("stored", "image_too_large", "PNG")
    # Text comes first: a big text file that happens to start with BM stays text.
    text = b"BM is a pair of initials\n" * 10
    assert (await classify(tmp_path, text)).reader == "text"
    assert opened == []
    # The control: at the cap Pillow is consulted.
    monkeypatch.setattr(filestore, "IMAGE_READER_MAX_BYTES", len(image))
    await classify(tmp_path, image)
    assert len(opened) == 1


def test_image_magic() -> None:
    assert filestore.image_magic(b"GIF89a....") == "GIF"
    assert filestore.image_magic(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "WEBP"
    assert filestore.image_magic(b"\x00\x00\x00\x1cftypavif") == "AVIF"
    assert filestore.image_magic(b"\x00\x00\x00\x1cftypheic") is None
    assert filestore.image_magic(b"II*\x00") == "TIFF"
    assert filestore.image_magic(b"hello") is None


# --- paths and modes ---------------------------------------------------------


def test_resolvers_refuse_bad_ids_and_escapes(tmp_path: Path) -> None:
    data = tmp_path / "data"
    assert filestore.blob_path(data, HEX) == (
        data / "project-files" / "blobs" / HEX[:2] / HEX
    ).resolve()
    assert filestore.part_path(data, HEX).name == f"{HEX}.part"
    assert filestore.preview_dir(data, HEX) == (data / "cache" / "previews" / HEX).resolve()
    for bad in ("x" * 32, HEX.upper(), HEX[:31], HEX + "0", "../" + HEX[3:], f"{HEX[:31]}\n"):
        for resolver in (filestore.blob_path, filestore.part_path, filestore.preview_dir):
            with pytest.raises(ValueError):
                resolver(data, bad)
    outside = tmp_path / "outside"
    outside.mkdir()
    (data / "project-files" / "blobs").mkdir(parents=True)
    (data / "project-files" / "blobs" / HEX[:2]).symlink_to(outside)
    with pytest.raises(ValueError, match="escapes"):
        filestore.blob_path(data, HEX)


def test_files_and_directories_get_their_modes_under_a_tight_umask(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    old = os.umask(0o077)
    try:
        part = filestore.part_path(data, HEX)
        sink = StreamSink(part)
        sink.write(b"x")
        sink.close()
        filestore.place_blob(data, part, HEX)
    finally:
        os.umask(old)
    blob = filestore.blob_path(data, HEX)
    assert stat.S_IMODE(blob.stat().st_mode) == 0o644
    for directory in (
        data / "project-files",
        data / "project-files" / "incoming",
        data / "project-files" / "blobs",
        blob.parent,
    ):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o755, directory
    assert not part.exists()


def test_unlink_blobs_is_best_effort(tmp_path: Path) -> None:
    data = tmp_path / "data"
    blob = filestore.blob_path(data, HEX)
    blob.parent.mkdir(parents=True)
    blob.write_bytes(b"x")
    preview = filestore.preview_dir(data, HEX)
    (preview / "pdf-1024-20").mkdir(parents=True)
    (preview / "pdf-1024-20" / "page-0001.png").write_bytes(b"p")
    missing = "f" * 32
    assert filestore.unlink_blobs(data, [HEX, missing, "not-an-id"]) == 1
    assert not blob.exists() and not preview.exists()


# --- the disk reckoning ------------------------------------------------------


class DiskUsage(NamedTuple):
    total: int
    used: int
    free: int


def test_the_reckoning_reserves_what_uploads_still_have_to_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(filestore.shutil, "disk_usage", lambda path: DiskUsage(0, 0, 100))
    uploads = {"a": UploadSlot("x", declared=30, received=10), "b": UploadSlot("y", 50, 50)}
    assert filestore.reserved_bytes(uploads) == 20
    assert filestore.headroom(tmp_path, uploads, 50) == 30
    assert filestore.disk_ok(tmp_path, uploads, 50, extra=30)
    assert not filestore.disk_ok(tmp_path, uploads, 50, extra=31)
    # Four uploads of 30 against 100 free: each registers before asking, so
    # the fourth sees the other three and is refused.
    registered: dict[str, UploadSlot] = {}
    passed = []
    for uid in "abcd":
        registered[uid] = UploadSlot(uid, 30)
        passed.append(filestore.disk_ok(tmp_path, registered, 0))
    assert passed == [True, True, True, False]


# --- release -----------------------------------------------------------------


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    db_file = tmp_path / "t.db"
    await run_migrations(db_file)
    conn = await connect(db_file)
    for uid in ("u", "w"):
        await conn.execute(
            "INSERT INTO users (uid, username, is_seen_admin, last_seen) VALUES (?, ?, 0, 't')",
            (uid, uid),
        )
        await conn.execute(
            "INSERT INTO projects (id, owner_uid, name, created_at, updated_at)"
            " VALUES (?, ?, 'P', 't', 't')",
            (f"p{uid}", uid),
        )
    await conn.commit()
    try:
        yield conn
    finally:
        await conn.close()


async def add_blob(conn: aiosqlite.Connection, blob_id: str, uid: str = "u") -> None:
    await conn.execute(
        "INSERT INTO file_blobs (id, owner_uid, sha256, size, created_at)"
        " VALUES (?, ?, ?, 1, 't')",
        (blob_id, uid, blob_id),
    )


async def add_version(
    conn: aiosqlite.Connection,
    version_id: str,
    blob_id: str,
    entry_id: str | None,
    number: int,
    hidden: bool = False,
) -> None:
    await conn.execute(
        "INSERT INTO project_file_versions (id, project_id, owner_uid, entry_id, number,"
        " blob_id, size, action, reader, hidden_at, created_at)"
        " VALUES (?, 'pu', 'u', ?, ?, ?, 1, 'uploaded', 'text', ?, 't')",
        (version_id, entry_id, number, blob_id, "t" if hidden else None),
    )


async def test_release_keeps_what_is_visible_or_referenced(db: aiosqlite.Connection) -> None:
    await db.execute(
        "INSERT INTO project_entries (id, project_id, owner_uid, parent_id, kind, name,"
        " name_key, created_at, updated_at) VALUES ('f', 'pu', 'u', NULL, 'file', 'a', 'a',"
        " 't', 't')"
    )
    for blob_id in ("keep", "detached", "hidden", "referenced", "orphan"):
        await add_blob(db, blob_id)
    await add_blob(db, "other-user", "w")
    await add_version(db, "v-hidden", "hidden", "f", 1, hidden=True)
    await add_version(db, "v-keep", "keep", "f", 2)
    await add_version(db, "v-referenced", "referenced", "f", 3, hidden=True)
    await add_version(db, "v-detached", "detached", None, 1)
    await db.execute(
        "INSERT INTO attachments (id, user_uid, kind, filename, mime, size, created_at,"
        " version_id) VALUES ('a', 'u', 'text', 'a', 'text/plain', 1, 't', 'v-referenced')"
    )
    released = await filestore.release_versions(db, "u")
    await db.commit()
    assert sorted(released) == ["detached", "hidden", "orphan"]
    cursor = await db.execute("SELECT id FROM project_file_versions ORDER BY id")
    assert [row[0] for row in await cursor.fetchall()] == ["v-keep", "v-referenced"]
    cursor = await db.execute("SELECT id FROM file_blobs ORDER BY id")
    assert [row[0] for row in await cursor.fetchall()] == ["keep", "other-user", "referenced"]
    # gc alone: nothing left to collect for u; w's orphan waits for w.
    assert await filestore.gc_blobs(db, "u") == []
    assert await filestore.gc_blobs(db, "w") == ["other-user"]
