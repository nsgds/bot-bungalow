"""Encrypted projects: the primitives.

A project key K (32 random bytes) is never stored in plaintext: it is wrapped
under a key derived from the project's password (Argon2id) and, while unlocked,
travels in a cookie sealed under a per-unlock secret the server holds
(``keyring``). Text values of an encrypted project are stored as BLOBs that
start with ``MAGIC``; plaintext in those columns is always TEXT, so the two can
never be confused. Every format carries ``VERSION``.
"""

import base64
import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

VERSION = 1
MAGIC = b"BK1"
WRAP_MAGIC = b"BKW"
KEY_BYTES = 32
NONCE_BYTES = 12
SALT_BYTES = 16

KDF_MEMORY_KIB = 256 * 1024
KDF_ITERATIONS = 5
KDF_LANES = 1

PASSWORD_MIN = 12
PASSWORD_MAX = 1024


class CryptoError(Exception):
    """A value, wrap or cookie that does not open: wrong key, tampered, or
    a format this code does not know."""


@dataclass(frozen=True)
class KdfParams:
    memory_kib: int
    iterations: int
    lanes: int
    salt: bytes

    def to_json(self) -> str:
        return json.dumps(
            {
                "v": VERSION,
                "alg": "argon2id",
                "m": self.memory_kib,
                "t": self.iterations,
                "p": self.lanes,
                "salt": base64.b64encode(self.salt).decode(),
            }
        )

    @classmethod
    def from_json(cls, text: str) -> "KdfParams":
        data = json.loads(text)
        if data.get("v") != VERSION or data.get("alg") != "argon2id":
            raise CryptoError("unknown kdf record")
        return cls(int(data["m"]), int(data["t"]), int(data["p"]), base64.b64decode(data["salt"]))

    @classmethod
    def fresh(cls) -> "KdfParams":
        return cls(KDF_MEMORY_KIB, KDF_ITERATIONS, KDF_LANES, os.urandom(SALT_BYTES))


def new_key() -> bytes:
    return os.urandom(KEY_BYTES)


def derive_kek(password: str, params: KdfParams) -> bytes:
    """Slow by design (~0.6 s, 256 MiB): callers run it in a thread, one at a time."""
    return Argon2id(
        salt=params.salt,
        length=KEY_BYTES,
        iterations=params.iterations,
        lanes=params.lanes,
        memory_cost=params.memory_kib,
    ).derive(password.encode("utf-8"))


def _subkey(key: bytes, purpose: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(), length=KEY_BYTES, salt=None, info=purpose.encode()
    ).derive(key)


def _seal(key: bytes, plaintext: bytes, aad: bytes) -> bytes:
    nonce = os.urandom(NONCE_BYTES)
    return nonce + AESGCM(key).encrypt(nonce, plaintext, aad)


def _open(key: bytes, sealed: bytes, aad: bytes) -> bytes:
    if len(sealed) < NONCE_BYTES + 16:
        raise CryptoError("too short")
    try:
        return AESGCM(key).decrypt(sealed[:NONCE_BYTES], sealed[NONCE_BYTES:], aad)
    except InvalidTag as exc:
        raise CryptoError("does not open") from exc


def keyed_digest(key: bytes | bytearray, purpose: str, data: bytes) -> str:
    """A deterministic tag of ``data`` under one purpose's subkey of a project key:
    lets the database compare (unique names, dedup) without holding the value.
    Starts with ``\x01``, which no plain name key or hex digest can."""
    mac = hmac.new(_subkey(bytes(key), f"bk{VERSION}/{purpose}"), data, hashlib.sha256)
    return "\x01" + mac.hexdigest()


def _wrap_aad(project_id: str) -> bytes:
    return f"bk{VERSION}/wrap|{project_id}".encode()


def wrap_key(kek: bytes, key: bytes, project_id: str) -> bytes:
    return WRAP_MAGIC + bytes([VERSION]) + _seal(kek, key, _wrap_aad(project_id))


def unwrap_key(kek: bytes, wrapped: bytes, project_id: str) -> bytes:
    """K, or ``CryptoError`` — a wrong password and a tampered record look alike."""
    if wrapped[:3] != WRAP_MAGIC or len(wrapped) < 4 or wrapped[3] != VERSION:
        raise CryptoError("unknown wrap record")
    return _open(kek, wrapped[4:], _wrap_aad(project_id))


def _text_aad(project_id: str) -> bytes:
    return MAGIC + bytes([VERSION]) + project_id.encode()


def is_sealed(value: Any) -> bool:
    return isinstance(value, bytes) and value[:3] == MAGIC


def sealed_project(value: bytes) -> str:
    """The project id a sealed value names (read without opening it)."""
    if not is_sealed(value) or len(value) < 5 or value[3] != VERSION:
        raise CryptoError("not a sealed value")
    length = value[4]
    return value[5 : 5 + length].decode()


def seal_text(key: bytes, project_id: str, text: str) -> bytes:
    pid = project_id.encode()
    if len(pid) > 255:
        raise ValueError("project id too long")
    body = _seal(_subkey(key, f"bk{VERSION}/text"), text.encode("utf-8"), _text_aad(project_id))
    return MAGIC + bytes([VERSION, len(pid)]) + pid + body


def open_text(key: bytes, value: bytes) -> str:
    project_id = sealed_project(value)
    body = value[5 + len(project_id.encode()) :]
    return _open(_subkey(key, f"bk{VERSION}/text"), body, _text_aad(project_id)).decode("utf-8")


def _cookie_aad(project_id: str, uid: str, sid: bytes) -> bytes:
    return bytes([VERSION]) + project_id.encode() + b"|" + uid.encode() + b"|" + sid


SID_BYTES = 16


def seal_cookie(secret: bytes, key: bytes, project_id: str, uid: str, sid: bytes) -> str:
    blob = bytes([VERSION]) + sid + _seal(secret, key, _cookie_aad(project_id, uid, sid))
    return base64.urlsafe_b64encode(blob).decode().rstrip("=")


def cookie_sid(value: str) -> bytes:
    blob = _b64(value)
    if len(blob) < 1 + SID_BYTES or blob[0] != VERSION:
        raise CryptoError("unknown cookie")
    return blob[1 : 1 + SID_BYTES]


def open_cookie(secret: bytes, value: str, project_id: str, uid: str) -> bytes:
    blob = _b64(value)
    sid = cookie_sid(value)
    return _open(secret, blob[1 + SID_BYTES :], _cookie_aad(project_id, uid, sid))


def _b64(value: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, TypeError) as exc:
        raise CryptoError("not base64") from exc


RFC9106_ARGON2ID = bytes.fromhex("0d640df58d78766c08c037a34a8b53c9d01ef0452d75b65eb52520e96b01e659")


def self_check() -> None:
    """Argon2id and AES-GCM work in this build (RFC 9106's Argon2id vector), else raise."""
    tag = Argon2id(
        salt=b"\x02" * 16,
        length=32,
        iterations=3,
        lanes=4,
        memory_cost=32,
        ad=b"\x04" * 12,
        secret=b"\x03" * 8,
    ).derive(b"\x01" * 32)
    if tag != RFC9106_ARGON2ID:
        raise RuntimeError("Argon2id does not match RFC 9106 in this build")
    key = new_key()
    if open_text(key, seal_text(key, "self-check", "ok")) != "ok":
        raise RuntimeError("AES-GCM round trip failed in this build")
