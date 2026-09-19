"""SQLite access: per-request connections and the startup migration runner."""

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated

import aiosqlite
from fastapi import Depends, Request

DB_FILENAME = "bungalow.db"
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def db_path(data_dir: Path) -> Path:
    return data_dir / DB_FILENAME


async def connect(path: Path) -> aiosqlite.Connection:
    """Open a connection with the invariants every query relies on:
    WAL journal, foreign keys enforced, rows addressable by column name."""
    db = await aiosqlite.connect(path)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA foreign_keys=ON")
    return db


async def get_db(request: Request) -> AsyncIterator[aiosqlite.Connection]:
    """FastAPI dependency: one connection per request, closed when the request ends.
    Routes commit explicitly; an unhandled exception drops uncommitted work."""
    db = await connect(db_path(request.app.state.settings.data_dir))
    try:
        yield db
    finally:
        await db.close()


DbConnection = Annotated[aiosqlite.Connection, Depends(get_db)]


def _split_statements(script: str, *, source: str) -> list[str]:
    """Split a migration script on statement boundaries.
    ``sqlite3.complete_statement`` understands literals and comments, unlike a
    bare split; needed because ``execute()`` runs one statement and
    ``executescript()`` would COMMIT the migration transaction first.

    A trailing remainder that never completes — an unterminated literal, a
    trigger body without END — raises ``RuntimeError`` naming ``source``
    rather than being dropped: the caller's transaction then rolls back and
    ``user_version`` stays put, so the file can be fixed and re-run. Trailing
    comments after the last ``;`` are a remainder too, but one that
    completes with a bare terminator: executed as the no-op they are."""
    statements: list[str] = []
    buffer = ""
    for chunk in script.split(";"):
        buffer += chunk + ";"
        if sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            if statement != ";":
                statements.append(statement)
            buffer = ""
    remainder = buffer.strip()
    if remainder:
        if not sqlite3.complete_statement(remainder + "\n;"):
            raise RuntimeError(f"migration {source}: incomplete trailing statement")
        statements.append(remainder)
    return statements


async def run_migrations(path: Path, migrations_dir: Path = MIGRATIONS_DIR) -> None:
    """Apply numbered migrations (``NNN_name.sql``) newer than ``PRAGMA user_version``,
    in filename order, each inside one transaction that also bumps user_version —
    a failed migration leaves the version untouched. The database is user data:
    it is never recreated, and no schema change ships without its migration.

    Safe under concurrent startups sharing one DB file: migrators serialize on
    an OS flock BEFORE touching SQLite, so the loser waits and then re-reads a
    user_version the winner already bumped. busy_timeout alone cannot carry
    this — SQLite skips the busy handler on some lock paths (the exclusive
    lock for switching INTO WAL mode among them), so two concurrent starters
    would see instant "database is locked" failures once there are two
    migration files' worth of write windows. The flock also releases on
    process death, so a crashed migrator never wedges the next boot."""
    import fcntl  # POSIX-only, matching the shipped container; keep the dependency local

    path.parent.mkdir(parents=True, exist_ok=True)
    lock_handle = (path.parent / (path.name + ".migrate-lock")).open("w")
    try:
        # Blocking acquire in a worker thread — the event loop must keep
        # serving (in-process racers included; flock contends across fds).
        await asyncio.to_thread(fcntl.flock, lock_handle, fcntl.LOCK_EX)
        await _apply_migrations(path, migrations_dir)
    finally:
        lock_handle.close()  # releases the flock


async def _apply_migrations(path: Path, migrations_dir: Path) -> None:
    db = await aiosqlite.connect(path, isolation_level=None)
    try:
        await db.execute("PRAGMA busy_timeout=5000")
        await db.execute("PRAGMA journal_mode=WAL")
        for file in sorted(migrations_dir.glob("[0-9]*.sql")):
            number = int(file.name.split("_", 1)[0])
            await db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await db.execute("PRAGMA user_version")
                row = await cursor.fetchone()
                version = int(row[0]) if row else 0
                if number <= version:
                    await db.rollback()
                    continue
                sql = file.read_text().strip()
                if not sql.endswith(";"):
                    sql += ";"
                for statement in _split_statements(sql, source=file.name):
                    await db.execute(statement)
                await db.execute(f"PRAGMA user_version = {number}")
                await db.commit()
            except BaseException:
                await db.rollback()
                raise
        # M8.11: a file stamped by a NEWER build is refused, not opened —
        # older code reading newer rows does the wrong thing silently (a
        # document row became a text block once). Run the build that wrote
        # it, or restore the snapshot taken before it migrated.
        cursor = await db.execute("PRAGMA user_version")
        row = await cursor.fetchone()
        version = int(row[0]) if row else 0
        newest = max(
            (int(f.name.split("_", 1)[0]) for f in migrations_dir.glob("[0-9]*.sql")), default=0
        )
        if version > newest:
            raise RuntimeError(
                f"database schema {version} is newer than this build's {newest}:"
                " run the build that wrote it, or restore the snapshot taken before it migrated"
            )
    finally:
        await db.close()
