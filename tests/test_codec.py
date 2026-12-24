import aiosqlite
import pytest

from bungalow import codec, crypto, keyring
from bungalow.keyring import Lease, ProjectLocked

KEY = crypto.new_key()


@pytest.fixture
async def conn():
    c = await aiosqlite.connect(":memory:")
    c.row_factory = codec.Row
    yield c
    await c.close()


@pytest.fixture(autouse=True)
def clean():
    codec._encrypted.clear()
    codec._conversation_project.clear()
    yield
    keyring.release_all()
    codec._encrypted.clear()
    codec._conversation_project.clear()


async def one(conn, sql, params=()):
    cursor = await conn.execute(sql, params)
    return await cursor.fetchone()


async def test_row_behaves_like_sqlite_row(conn):
    row = await one(conn, "SELECT 1 AS a, 'x' AS B, NULL AS c")
    assert row["a"] == 1 and row["b"] == "x" and row["A"] == 1 and row[1] == "x"
    assert row[-1] is None and row[0:2] == (1, "x")
    assert row.keys() == ["a", "B", "c"] and len(row) == 3
    assert list(row) == [1, "x", None] and dict(row) == {"a": 1, "B": "x", "c": None}
    a, b, c = row
    assert (a, b, c) == (1, "x", None)
    with pytest.raises(IndexError):
        row["missing"]
    assert row == await one(conn, "SELECT 1 AS a, 'x' AS B, NULL AS c")


async def test_sealed_value_opens_with_lease_only(conn):
    sealed = crypto.seal_text(KEY, "p1", "secret")
    row = await one(conn, "SELECT ? AS v, 'plain' AS w", (sealed,))
    assert row["w"] == "plain"
    assert row.raw("v") == sealed and row.peek("v") is None
    with pytest.raises(ProjectLocked):
        row["v"]
    with pytest.raises(ProjectLocked):
        dict(row)
    keyring.hold(Lease("p1", bytearray(KEY)))
    assert row["v"] == "secret" and dict(row)["v"] == "secret"


async def test_opened_value_is_cached(conn, monkeypatch):
    sealed = crypto.seal_text(KEY, "p1", "secret")
    row = await one(conn, "SELECT ? AS v", (sealed,))
    keyring.hold(Lease("p1", bytearray(KEY)))
    calls = []
    real = crypto.open_text
    monkeypatch.setattr(crypto, "open_text", lambda *a: calls.append(1) or real(*a))
    assert row["v"] == row[0] == "secret"
    assert len(calls) == 1


async def test_other_blobs_untouched(conn):
    row = await one(conn, "SELECT x'89504e47' AS png, x'424b5701' AS wrap")
    assert row["png"] == b"\x89PNG" and row["wrap"] == b"BKW\x01"


def test_seal_plain_project_passthrough():
    assert codec.seal("p1", "text") == "text"
    assert codec.seal(None, "text") == "text"


def test_seal_encrypted_needs_lease():
    codec.mark_encrypted("p1")
    assert codec.seal("p1", None) is None and codec.seal("p1", "") == ""
    with pytest.raises(ProjectLocked):
        codec.seal("p1", "text")
    keyring.hold(Lease("p1", bytearray(KEY)))
    sealed = codec.seal("p1", "text")
    assert crypto.sealed_project(sealed) == "p1"
    assert codec.seal("p1", sealed) is sealed
    with pytest.raises(ValueError):
        codec.seal("p1", crypto.seal_text(KEY, "p2", "x"))


async def test_project_of_caches(conn):
    await conn.execute("CREATE TABLE conversations (id TEXT, project_id TEXT)")
    await conn.execute("INSERT INTO conversations VALUES ('c1', 'p1'), ('c2', NULL)")
    assert await codec.project_of(conn, "c1") == "p1"
    assert await codec.project_of(conn, "c2") is None
    await conn.execute("DELETE FROM conversations")
    assert await codec.project_of(conn, "c1") == "p1"
    codec.forget_project("p1")
    assert await codec.project_of(conn, "c1") is None
