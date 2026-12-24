"""Where encrypted projects meet the database.

Reads: every connection's rows decrypt a sealed value when it is accessed,
with the key this task holds (``keyring``); without one, ``ProjectLocked``.
Writes: each write site of an encrypted column passes its value through
``seal``. The triggers of migration 029 refuse plaintext that slips past.
"""

import sqlite3
from collections.abc import Iterator
from typing import Any

import aiosqlite

from bungalow import crypto, keyring
from bungalow.keyring import ProjectLocked

_encrypted: set[str] = set()
_conversation_project: dict[str, str | None] = {}


async def load(conn: aiosqlite.Connection) -> None:
    cursor = await conn.execute("SELECT id FROM projects WHERE encrypted = 1")
    _encrypted.clear()
    _encrypted.update(row[0] for row in await cursor.fetchall())
    _conversation_project.clear()


def mark_encrypted(project_id: str) -> None:
    _encrypted.add(project_id)


def forget_project(project_id: str) -> None:
    """A deleted project. Its id stays marked encrypted until a restart: work
    that outlives the delete seals what it writes, or fails, and never takes
    the plain path. Ids are never reused."""
    for cid in [c for c, p in _conversation_project.items() if p == project_id]:
        del _conversation_project[cid]


def is_encrypted(project_id: str | None) -> bool:
    return project_id is not None and project_id in _encrypted


def encrypted_ids() -> frozenset[str]:
    return frozenset(_encrypted)


async def project_of(conn: aiosqlite.Connection, conversation_id: str) -> str | None:
    if conversation_id in _conversation_project:
        return _conversation_project[conversation_id]
    cursor = await conn.execute(
        "SELECT project_id FROM conversations WHERE id = ?", (conversation_id,)
    )
    row = await cursor.fetchone()
    project_id = row[0] if row is not None else None
    if row is not None:
        _conversation_project[conversation_id] = project_id
    return project_id


async def encrypted_conversation(conn: aiosqlite.Connection, conversation_id: str) -> bool:
    return is_encrypted(await project_of(conn, conversation_id))


def seal(project_id: str | None, value: Any) -> Any:
    """The value to store: unchanged for a plain project (and for NULL and '')."""
    if value is None or value == "" or not is_encrypted(project_id):
        return value
    if crypto.is_sealed(value):
        if crypto.sealed_project(value) != project_id:
            raise ValueError("sealed for another project")
        return value
    return crypto.seal_text(keyring.key_for(project_id), project_id, value)


async def seal_for(conn: aiosqlite.Connection, conversation_id: str, value: Any) -> Any:
    return seal(await project_of(conn, conversation_id), value)


def open_value(value: Any) -> Any:
    if not crypto.is_sealed(value):
        return value
    project_id = crypto.sealed_project(value)
    return crypto.open_text(keyring.key_for(project_id), value)


_UNSET = object()
_name_maps: dict[tuple[str, ...], dict[str, int]] = {}


class Row:
    """``sqlite3.Row``'s interface, decrypting sealed values lazily and once."""

    __slots__ = ("_index", "_names", "_opened", "_values")

    def __init__(self, cursor: sqlite3.Cursor, values: tuple[Any, ...]):
        names = tuple(d[0] for d in cursor.description)
        index = _name_maps.get(names)
        if index is None:
            index = {}
            for i, name in enumerate(names):
                index.setdefault(name.lower(), i)
            if len(_name_maps) < 4096:
                _name_maps[names] = index
        self._names = names
        self._values = values
        self._index = index
        self._opened: list[Any] | None = None

    def _position(self, key: int | str) -> int:
        if isinstance(key, str):
            try:
                return self._index[key.lower()]
            except KeyError:
                raise IndexError("No item with that key") from None
        return range(len(self._values))[key]

    def _open(self, i: int) -> Any:
        value = self._values[i]
        if not crypto.is_sealed(value):
            return value
        if self._opened is None:
            self._opened = [_UNSET] * len(self._values)
        cached = self._opened[i]
        if cached is _UNSET:
            cached = self._opened[i] = open_value(value)
        return cached

    def __getitem__(self, key: int | str | slice) -> Any:
        if isinstance(key, slice):
            return tuple(self._open(i) for i in range(len(self._values))[key])
        return self._open(self._position(key))

    def raw(self, key: int | str) -> Any:
        return self._values[self._position(key)]

    def peek(self, key: int | str) -> Any:
        """The value, or None when its project is locked here."""
        try:
            return self[key]
        except ProjectLocked:
            return None

    def keys(self) -> list[str]:
        return list(self._names)

    def __len__(self) -> int:
        return len(self._values)

    def __iter__(self) -> Iterator[Any]:
        return (self._open(i) for i in range(len(self._values)))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Row):
            return NotImplemented
        return self._names == other._names and self._values == other._values

    def __hash__(self) -> int:
        return hash((self._names, self._values))

    def __repr__(self) -> str:
        return f"<Row {len(self._values)} columns>"


def peek(row: Any, key: str) -> Any:
    if isinstance(row, Row):
        return row.peek(key)
    return row[key]


def raw(row: Any, key: str) -> Any:
    if isinstance(row, Row):
        return row.raw(key)
    return row[key]
