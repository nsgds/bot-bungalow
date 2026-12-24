import base64

import pytest

from bungalow import crypto
from bungalow.crypto import CryptoError

FAST = crypto.KdfParams(memory_kib=8, iterations=1, lanes=1, salt=b"\x01" * 16)


def test_kdf_params_round_trip():
    params = crypto.KdfParams.fresh()
    assert crypto.KdfParams.from_json(params.to_json()) == params
    assert params.memory_kib == 256 * 1024 and params.iterations == 5


def test_kdf_rejects_unknown_record():
    with pytest.raises(CryptoError):
        crypto.KdfParams.from_json('{"v": 2, "alg": "argon2id"}')


def test_wrap_round_trip_and_wrong_password():
    key = crypto.new_key()
    kek = crypto.derive_kek("correct horse battery", FAST)
    wrapped = crypto.wrap_key(kek, key, "p1")
    assert crypto.unwrap_key(crypto.derive_kek("correct horse battery", FAST), wrapped, "p1") == key
    with pytest.raises(CryptoError):
        crypto.unwrap_key(crypto.derive_kek("wrong horse battery", FAST), wrapped, "p1")


def test_wrap_is_never_a_sealed_value():
    wrapped = crypto.wrap_key(crypto.new_key(), crypto.new_key(), "p1")
    assert wrapped[:4] == b"BKW\x01" and not crypto.is_sealed(wrapped)


def test_wrap_bound_to_project():
    key = crypto.new_key()
    kek = crypto.derive_kek("pw-pw-pw-pw-pw", FAST)
    with pytest.raises(CryptoError):
        crypto.unwrap_key(kek, crypto.wrap_key(kek, key, "p1"), "p2")


def test_text_round_trip_and_format():
    key = crypto.new_key()
    for text in ["", "hello", "ünïcødé 🙂" * 50]:
        sealed = crypto.seal_text(key, "proj", text)
        assert crypto.is_sealed(sealed)
        assert sealed[:5] == b"BK1\x01\x04" and sealed[5:9] == b"proj"
        assert crypto.sealed_project(sealed) == "proj"
        assert crypto.open_text(key, sealed) == text
    assert crypto.seal_text(key, "proj", "x") != crypto.seal_text(key, "proj", "x")


def test_text_tamper_and_wrong_key():
    key = crypto.new_key()
    sealed = bytearray(crypto.seal_text(key, "proj", "secret"))
    with pytest.raises(CryptoError):
        crypto.open_text(crypto.new_key(), bytes(sealed))
    sealed[-1] ^= 1
    with pytest.raises(CryptoError):
        crypto.open_text(key, bytes(sealed))


def test_text_relabelled_project_fails():
    key = crypto.new_key()
    sealed = crypto.seal_text(key, "pa", "secret")
    moved = sealed[:5] + b"pb" + sealed[7:]
    with pytest.raises(CryptoError):
        crypto.open_text(key, moved)


def test_plain_values_are_not_sealed():
    assert not crypto.is_sealed("BK1 text")
    assert not crypto.is_sealed(None)
    assert not crypto.is_sealed(b"PNG")


def test_cookie_round_trip_and_binding():
    secret, key, sid = crypto.new_key(), crypto.new_key(), b"s" * 16
    value = crypto.seal_cookie(secret, key, "p1", "u1", sid)
    assert "=" not in value and crypto.cookie_sid(value) == sid
    assert crypto.open_cookie(secret, value, "p1", "u1") == key
    for pid, uid, sec in [
        ("p2", "u1", secret),
        ("p1", "u2", secret),
        ("p1", "u1", crypto.new_key()),
    ]:
        with pytest.raises(CryptoError):
            crypto.open_cookie(sec, value, pid, uid)


def test_cookie_sid_swap_fails():
    secret, key = crypto.new_key(), crypto.new_key()
    value = crypto.seal_cookie(secret, key, "p1", "u1", b"a" * 16)
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    swapped = base64.urlsafe_b64encode(raw[:1] + b"b" * 16 + raw[17:]).decode().rstrip("=")
    with pytest.raises(CryptoError):
        crypto.open_cookie(secret, swapped, "p1", "u1")


def test_cookie_garbage():
    for value in ["", "!!!", "AA"]:
        with pytest.raises(CryptoError):
            crypto.open_cookie(crypto.new_key(), value, "p1", "u1")


GOLDEN_KEY = bytes(range(32))
GOLDEN_TEXT = bytes.fromhex(
    "424b310106676f6c64656ea9b79c68c9c8e6078fd2a7c0b7a9c794a00da42dff"
    "58856988f4840ae8cdea935c511aed26e0a9a37332c5"
)
GOLDEN_WRAP = bytes.fromhex(
    "424b5701b81a909009fc847e52f8e0164e2a01143ebb28d5da43f2cd22e8ff30"
    "5d32f09d74916a56212e091cfdd6daa2398a5a57a3a37045c975b4a98c2d4db6"
)
GOLDEN_COOKIE = (
    "AWdnZ2dnZ2dnZ2dnZ2dnZ2eFaJfSWAU_-U5zUelzgeXy28xltkK3ps2mj9b"
    "FCoCqmVav0Pzin-EJQACcwf_z4TwyRs1_cOuxESnAQ5o"
)


def test_frozen_formats_still_open():
    assert crypto.open_text(GOLDEN_KEY, GOLDEN_TEXT) == "frozen text ✓"
    kek = crypto.derive_kek("golden-password-1", crypto.KdfParams(8, 1, 1, b"\x02" * 16))
    assert crypto.unwrap_key(kek, GOLDEN_WRAP, "golden") == GOLDEN_KEY
    assert crypto.open_cookie(bytes(32), GOLDEN_COOKIE, "golden", "u1") == GOLDEN_KEY


def test_self_check_passes():
    crypto.self_check()
