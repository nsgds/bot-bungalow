import io
import os
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from PIL import Image

from bungalow import blobcrypt, crypto

KEY = crypto.new_key()
OTHER = crypto.new_key()
C = blobcrypt.CHUNK
T = blobcrypt.TAG
SIZES = [0, 1, C - 1, C, C + 1, 3 * C, 3 * C + 7]


def make(path: Path, data: bytes, pid: str = "p1", key: bytes = KEY) -> None:
    writer = blobcrypt.SealedWriter(path, pid, project_key=key)
    for start in range(0, len(data), 40_000):
        writer.write(data[start : start + 40_000])
    writer.close()


def header_len(pid: str = "p1") -> int:
    return 3 + 2 + len(pid) + blobcrypt.SALT + 4


def opens(path: Path, pid: str = "p1", key: bytes = KEY) -> None:
    with blobcrypt.SealedReader(path, pid, project_key=key) as reader:
        reader.check()


@pytest.mark.parametrize("size", SIZES)
def test_round_trip_and_size(tmp_path, size):
    data = os.urandom(size)
    path = tmp_path / "f"
    make(path, data)
    assert blobcrypt.file_size(path, "p1") == size
    assert blobcrypt.read_bytes(path, "p1", project_key=KEY) == data
    opens(path)


def test_exact_multiple_has_one_canonical_form(tmp_path):
    path = tmp_path / "f"
    make(path, os.urandom(2 * C))
    assert path.stat().st_size == header_len() + 2 * (C + T)


def test_seek_and_read_at_every_edge(tmp_path):
    data = os.urandom(3 * C + 11)
    path = tmp_path / "f"
    make(path, data)
    with blobcrypt.SealedReader(path, "p1", project_key=KEY) as reader:
        for start in (0, 1, C - 1, C, C + 1, 2 * C, len(data) - 1, len(data)):
            for length in (1, 2, C, C + 2, 10 * C):
                reader.seek(start)
                assert reader.read(length) == data[start : start + length]
        reader.seek(-3, io.SEEK_END)
        assert reader.read() == data[-3:]
        assert reader.read(5) == b""


def test_iter_range(tmp_path):
    data = os.urandom(3 * C + 5)
    path = tmp_path / "f"
    make(path, data)
    got = b"".join(blobcrypt.iter_range(path, "p1", C - 6, 2 * C + 9, project_key=KEY, piece=1000))
    assert got == data[C - 6 : 2 * C + 9]


def test_explicit_file_keys_without_the_project_key(tmp_path):
    salt, file_key = blobcrypt.new_file_key("p1", KEY)
    path = tmp_path / "f"
    writer = blobcrypt.SealedWriter(path, "p1", salt=salt, file_key=file_key)
    writer.write(b"page bytes")
    writer.close()
    assert blobcrypt.read_bytes(path, "p1", file_key=file_key) == b"page bytes"
    assert blobcrypt.read_bytes(path, "p1", project_key=KEY) == b"page bytes"
    with pytest.raises(ValueError):
        blobcrypt.SealedWriter(tmp_path / "g", "p1", file_key=file_key)


def test_writers_only_create(tmp_path):
    path = tmp_path / "f"
    make(path, b"one")
    with pytest.raises(FileExistsError):
        make(path, b"two")
    with pytest.raises(FileExistsError):
        blobcrypt.write_bytes(path, None, b"plain")


def test_readers_are_told_what_to_expect(tmp_path):
    plain = tmp_path / "plain"
    plain.write_bytes(b"hello")
    sealed = tmp_path / "sealed"
    make(sealed, b"secret")
    with blobcrypt.open_file(plain, None) as handle:
        assert handle.read() == b"hello"
    assert blobcrypt.file_size(plain, None) == 5
    for call in (
        lambda: blobcrypt.open_file(plain, "p1"),
        lambda: blobcrypt.open_file(sealed, None),
        lambda: blobcrypt.open_file(sealed, "p2", project_key=KEY),
        lambda: blobcrypt.file_size(sealed, None),
        lambda: blobcrypt.file_size(sealed, "p2"),
        lambda: blobcrypt.file_size(plain, "p1"),
    ):
        with pytest.raises(crypto.CryptoError):
            call()


def test_a_plain_file_starting_with_the_magic_stays_plain(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_bytes(b"BKF\x01 notes, not a sealed file")
    assert blobcrypt.read_bytes(path, None) == b"BKF\x01 notes, not a sealed file"
    assert blobcrypt.file_size(path, None) == path.stat().st_size


def test_ciphertext_hides_the_plaintext(tmp_path):
    path = tmp_path / "f"
    make(path, b"canary-\xc3\xa9-" * 20000)
    assert b"canary" not in path.read_bytes()


def _mutated(tmp_path, data, mutate):
    path = tmp_path / "f"
    make(path, data)
    raw = bytes(mutate(bytearray(path.read_bytes())))
    path.unlink()
    path.write_bytes(raw)
    return path


H = header_len()
BLOCK = C + T


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda r: r[:-1], id="truncated-byte"),
        pytest.param(lambda r: r[: H + 2 * BLOCK], id="dropped-last-chunk"),
        pytest.param(
            lambda r: r[:H] + r[H + BLOCK : H + 2 * BLOCK] + r[H : H + BLOCK] + r[H + 2 * BLOCK :],
            id="swapped-chunks",
        ),
        pytest.param(lambda r: r[: H + 5] + bytes([r[H + 5] ^ 1]) + r[H + 6 :], id="flipped-body"),
        pytest.param(lambda r: r[:-3] + bytes([r[-3] ^ 1]) + r[-2:], id="flipped-tag"),
        pytest.param(lambda r: r[:10] + bytes([r[10] ^ 1]) + r[11:], id="flipped-salt"),
        pytest.param(lambda r: r[:3] + bytes([2]) + r[4:], id="unknown-version"),
        pytest.param(
            lambda r: r[: H - 4] + (1024).to_bytes(4, "big") + r[H:], id="other-chunk-size"
        ),
        pytest.param(lambda r: r + r[H : H + T], id="appended-bytes"),
    ],
)
def test_tampering_fails(tmp_path, mutate):
    path = _mutated(tmp_path, os.urandom(3 * C + 100), mutate)
    with pytest.raises(crypto.CryptoError):
        opens(path)


def test_noncanonical_exact_multiple_is_refused(tmp_path):
    """Two non-last chunks plus an empty last one: valid tags, a form the writer never makes."""
    path = tmp_path / "f"
    make(path, b"x")
    head = path.read_bytes()[:H]
    salt = head[H - 4 - blobcrypt.SALT : H - 4]
    aead = AESGCM(blobcrypt.derive_file_key(KEY, salt))
    plain = os.urandom(2 * C)
    body = b"".join(
        aead.encrypt(blobcrypt._nonce(i, False), plain[i * C : (i + 1) * C], head) for i in range(2)
    )
    body += aead.encrypt(blobcrypt._nonce(2, True), b"", head)
    path.unlink()
    path.write_bytes(head + body)
    with pytest.raises(crypto.CryptoError):
        opens(path)


def test_wrong_key_and_grafted_header(tmp_path):
    path = tmp_path / "f"
    make(path, b"secret")
    with pytest.raises(crypto.CryptoError):
        blobcrypt.read_bytes(path, "p1", project_key=OTHER)
    other = tmp_path / "g"
    make(other, b"secret", pid="p2")
    graft = other.read_bytes()[: header_len("p2")] + path.read_bytes()[H:]
    path.unlink()
    path.write_bytes(graft)
    with pytest.raises(crypto.CryptoError):
        blobcrypt.read_bytes(path, "p2", project_key=KEY)


def test_abandoned_writer_does_not_open(tmp_path):
    path = tmp_path / "f"
    writer = blobcrypt.SealedWriter(path, "p1", project_key=KEY)
    writer.write(os.urandom(3 * C))
    writer.abandon()
    with pytest.raises(crypto.CryptoError):
        opens(path)


def test_pillow_and_pdfium_read_through_the_reader(tmp_path):
    image = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 10, 10)).save(image, "PNG")
    path = tmp_path / "img"
    make(path, image.getvalue())
    with blobcrypt.open_file(path, "p1", project_key=KEY) as handle, Image.open(handle) as opened:
        assert opened.size == (40, 30)
        opened.load()
    pdfium = pytest.importorskip("pypdfium2")
    document = pdfium.PdfDocument.new()
    document.new_page(200, 100)
    out = io.BytesIO()
    document.save(out)
    pdf = tmp_path / "pdf"
    make(pdf, out.getvalue())
    with blobcrypt.open_file(pdf, "p1", project_key=KEY) as handle:
        opened_pdf = pdfium.PdfDocument(handle)
        assert len(opened_pdf) == 1
        opened_pdf.close()


GOLDEN = Path(__file__).parent / "golden"
GOLDEN_SIZES = {"file-empty.bkf": 0, "file-multiple.bkf": C, "file-odd.bkf": C + 5}


def test_golden_sealed_files_open():
    key = bytes.fromhex((GOLDEN / "file-key.hex").read_text().strip())
    for name, size in GOLDEN_SIZES.items():
        data = blobcrypt.read_bytes(GOLDEN / name, "golden-project", project_key=key)
        assert data == bytes(i % 251 for i in range(size)), name
