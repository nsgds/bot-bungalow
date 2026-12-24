"""Encrypted projects: sealed files on disk.

Every byte of an encrypted project's content on disk (blobs, uploads in
progress, attachment files, cached renditions) is a sealed file: a header
naming the project and a per-file salt, then the plaintext in 64 KiB chunks,
each AES-256-GCM under a key derived from the project key and the salt. A
chunk's nonce is its index plus a last-chunk flag and its associated data is
the header, so truncation, reordering and moving chunks between files fail.

Rules (counter nonces are safe only under them):
- a writer only creates a file (O_EXCL) with a fresh salt; nothing reopens,
  appends to or resumes a sealed file;
- the last chunk is always present: empty for an empty file, full for an
  exact multiple of the chunk size (the one canonical form);
- readers are told which project to expect (``None`` for a plain file) and
  refuse anything else.

The PDF render child gets file keys only, never the project key.
"""

import io
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from bungalow import crypto

MAGIC = b"BKF"
CHUNK = 64 * 1024
TAG = 16
SALT = 16

Key = bytes | bytearray


def derive_file_key(project_key: Key, salt: bytes) -> bytes:
    info = f"bk{crypto.VERSION}/file".encode() + salt
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(
        bytes(project_key)
    )


def _project_key(project_id: str) -> Key:
    from bungalow import keyring

    return keyring.key_for(project_id)


def new_file_key(project_id: str, project_key: Key | None = None) -> tuple[bytes, bytes]:
    """A fresh (salt, file key) for one file of the project."""
    salt = os.urandom(SALT)
    key = project_key if project_key is not None else _project_key(project_id)
    return salt, derive_file_key(key, salt)


class DamagedFile(crypto.CryptoError):
    """A stored file that doesn't open: bits changed, cut short, or another
    project's. Never a wrong key: the project's was proved at its unlock (its
    wrap is authenticated), and a locked one raises ``ProjectLocked`` before
    any byte is read. What a damaged plain file raises as a decoding error;
    the same handlers take both."""


def _header(project_id: str, salt: bytes) -> bytes:
    pid = project_id.encode()
    if not 0 < len(pid) <= 255:
        raise ValueError("bad project id")
    return MAGIC + bytes([crypto.VERSION, len(pid)]) + pid + salt + CHUNK.to_bytes(4, "big")


def _read_header(handle: IO[bytes]) -> tuple[bytes, str, bytes]:
    start = handle.read(5)
    if len(start) < 5 or start[:3] != MAGIC:
        raise DamagedFile("not a sealed file")
    if start[3] != crypto.VERSION:
        raise DamagedFile("unknown sealed file version")
    rest = handle.read(start[4] + SALT + 4)
    if start[4] == 0 or len(rest) != start[4] + SALT + 4:
        raise DamagedFile("short header")
    if int.from_bytes(rest[-4:], "big") != CHUNK:
        raise DamagedFile("unknown chunk size")
    try:
        pid = rest[: start[4]].decode()
    except UnicodeDecodeError as exc:
        raise DamagedFile("bad header") from exc
    return start + rest, pid, rest[start[4] : start[4] + SALT]


def _sealed_shape(handle: IO[bytes], file_size: int) -> bool:
    """Whether a file has a whole sealed header and a size that fits it: a plain
    file merely starting with the magic stays readable."""
    try:
        header, _, _ = _read_header(handle)
        _plain_size(file_size, len(header))
    except crypto.CryptoError:
        return False
    finally:
        handle.seek(0)
    return True


def _nonce(index: int, last: bool) -> bytes:
    return index.to_bytes(11, "big") + (b"\x01" if last else b"\x00")


def _chunk_count(size: int) -> int:
    return max(1, -(-size // CHUNK))


def _plain_size(file_size: int, header_len: int) -> int:
    full, rest = divmod(file_size - header_len, CHUNK + TAG)
    if rest == 0 and full > 0:
        return full * CHUNK
    if rest < TAG or (rest == TAG and full > 0):
        # Too short, or an empty last chunk after full ones (not the canonical form).
        raise DamagedFile("malformed sealed file")
    return full * CHUNK + rest - TAG


class SealedWriter(io.RawIOBase):
    """Write-only and streaming; creates ``path`` (it must not exist).
    ``close()`` seals the last chunk; ``abandon()`` leaves a file that never opens."""

    def __init__(
        self,
        path: Path | str,
        project_id: str,
        *,
        salt: bytes | None = None,
        file_key: bytes | None = None,
        project_key: Key | None = None,
    ):
        super().__init__()
        if file_key is None:
            salt, file_key = new_file_key(project_id, project_key)
        elif salt is None or len(salt) != SALT:
            raise ValueError("a file key needs its salt")
        self._header = _header(project_id, salt)
        self._aead = AESGCM(file_key)
        self._handle = open(path, "xb")  # noqa: SIM115 (owned until close)
        os.fchmod(self._handle.fileno(), 0o644)
        self._handle.write(self._header)
        self._buffer = bytearray()
        self._index = 0
        self.size = 0

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        view = memoryview(data).cast("B")
        self._buffer += view
        self.size += len(view)
        # Hold back up to one chunk: the last one is sealed with the flag at close.
        while len(self._buffer) > CHUNK:
            self._emit(bytes(self._buffer[:CHUNK]), last=False)
            del self._buffer[:CHUNK]
        return len(view)

    def _emit(self, plain: bytes, *, last: bool) -> None:
        self._handle.write(self._aead.encrypt(_nonce(self._index, last), plain, self._header))
        self._index += 1

    def fileno(self) -> int:
        return self._handle.fileno()

    def sync(self) -> None:
        """Flush the chunks sealed so far and drop them from the page cache."""
        self._handle.flush()
        fd = self._handle.fileno()
        os.fdatasync(fd)
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)

    def close(self) -> None:
        if self.closed:
            return
        try:
            self._emit(bytes(self._buffer), last=True)
            self._buffer.clear()
            self._handle.flush()
            os.fsync(self._handle.fileno())
        finally:
            self._handle.close()
            super().close()

    def abandon(self) -> None:
        self._buffer.clear()
        self._handle.close()
        super().close()


class SealedReader(io.RawIOBase):
    """Read-only and seekable over the plaintext of a file sealed for ``project_id``."""

    def __init__(
        self,
        path: Path | str,
        project_id: str,
        *,
        file_key: bytes | None = None,
        project_key: Key | None = None,
    ):
        super().__init__()
        self._handle = open(path, "rb")  # noqa: SIM115 (owned until close)
        try:
            self._header, pid, salt = _read_header(self._handle)
            if pid != project_id:
                raise DamagedFile("sealed for another project")
            if file_key is None:
                key = project_key if project_key is not None else _project_key(project_id)
                file_key = derive_file_key(key, salt)
            self._aead = AESGCM(file_key)
            self._size = _plain_size(os.fstat(self._handle.fileno()).st_size, len(self._header))
        except BaseException:
            self._handle.close()
            raise
        self._pos = 0
        self._cached: tuple[int, bytes] | None = None

    @property
    def size(self) -> int:
        return self._size

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._pos, io.SEEK_END: self._size}.get(whence)
        if base is None:
            raise ValueError("bad whence")
        if base + offset < 0:
            raise ValueError("negative seek")
        self._pos = base + offset
        return self._pos

    def _chunk(self, index: int) -> bytes:
        if self._cached is not None and self._cached[0] == index:
            return self._cached[1]
        self._handle.seek(len(self._header) + index * (CHUNK + TAG))
        sealed = self._handle.read(CHUNK + TAG)
        last = index == _chunk_count(self._size) - 1
        try:
            plain = self._aead.decrypt(_nonce(index, last), sealed, self._header)
        except InvalidTag as exc:
            raise DamagedFile("sealed file does not open") from exc
        self._cached = (index, plain)
        return plain

    def readinto(self, buffer: Any) -> int:
        view = memoryview(buffer).cast("B")
        done = 0
        while done < len(view) and self._pos < self._size:
            index, offset = divmod(self._pos, CHUNK)
            piece = self._chunk(index)[offset : offset + len(view) - done]
            if not piece:
                break
            view[done : done + len(piece)] = piece
            done += len(piece)
            self._pos += len(piece)
        return done

    def close(self) -> None:
        if not self.closed:
            self._handle.close()
            self._cached = None
            super().close()

    def check(self) -> None:
        """Opens every chunk, the last one's flag included, else ``CryptoError``."""
        for index in range(_chunk_count(self._size)):
            self._chunk(index)


def key_of(path: Path | str, project_id: str, project_key: Key | None = None) -> bytes:
    """The file key of a sealed file, from its header's salt: what a reader
    that must never hold the project key is given."""
    with open(path, "rb") as handle:
        _, pid, salt = _read_header(handle)
    if pid != project_id:
        raise DamagedFile("sealed for another project")
    return derive_file_key(project_key if project_key is not None else _project_key(pid), salt)


def open_file(
    path: Path | str,
    project_id: str | None,
    *,
    file_key: bytes | None = None,
    project_key: Key | None = None,
) -> IO[bytes]:
    """The plaintext of a file: a plain file when ``project_id`` is None (which
    must not be sealed), else a file sealed for that project."""
    if project_id is None:
        handle = open(path, "rb")  # noqa: SIM115 (returned to the caller)
        try:
            if _sealed_shape(handle, os.fstat(handle.fileno()).st_size):
                raise DamagedFile("a sealed file where a plain one was expected")
        except BaseException:
            handle.close()
            raise
        return handle
    reader = SealedReader(path, project_id, file_key=file_key, project_key=project_key)
    return io.BufferedReader(reader, buffer_size=CHUNK)


def read_bytes(path: Path | str, project_id: str | None, **keys: Any) -> bytes:
    with open_file(path, project_id, **keys) as handle:
        return handle.read()


def file_size(path: Path | str, project_id: str | None) -> int:
    """The plaintext size, without decrypting."""
    with open(path, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise DamagedFile("not a file")
        if project_id is None:
            if _sealed_shape(handle, st.st_size):
                raise DamagedFile("a sealed file where a plain one was expected")
            return st.st_size
        header, pid, _ = _read_header(handle)
    if pid != project_id:
        raise DamagedFile("sealed for another project")
    return _plain_size(st.st_size, len(header))


def write_bytes(path: Path | str, project_id: str | None, data: bytes, **keys: Any) -> None:
    """Creates ``path`` holding ``data``, sealed for ``project_id`` (plain when
    None), and fsyncs it."""
    if project_id is None:
        with open(path, "xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        return
    writer = SealedWriter(path, project_id, **keys)
    try:
        writer.write(data)
    except BaseException:
        writer.abandon()
        raise
    writer.close()


def iter_range(
    path: Path | str,
    project_id: str | None,
    start: int,
    end: int,
    *,
    piece: int = CHUNK,
    **keys: Any,
) -> Iterator[bytes]:
    """Plaintext bytes [start, end) of a file, in pieces."""
    with open_file(path, project_id, **keys) as handle:
        handle.seek(start)
        left = end - start
        while left > 0:
            data = handle.read(min(piece, left))
            if not data:
                return
            left -= len(data)
            yield data
