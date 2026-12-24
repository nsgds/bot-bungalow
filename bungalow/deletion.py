"""The one delete path for chats and projects, shared by the owners' delete
routes and the admin's cleanup, in one order: collect, delete and release
inside the caller's transaction (``delete_chat_rows``,
``delete_project_rows``); the caller commits; then ``unlink_deleted``.

A chat's unfinished turn — one a timed-out wind-down left, or a crash —
takes its file changes back first (``filestore.revert_turn``), under the
write lock, so a leftover step can't commit between the look and the
delete; a finished turn's changes stay, as the files' history. Its mail
closes with it (``mail.withdraw_deleted_chats``): everything still open
that is addressed to it, ``pending`` included — a request in every open
state, its asker told — what it sent that nothing has carried yet, and its
requests other chats are answering; an answer it already gave still
reaches its asker, and an answer waiting for it goes with it. The rows
stay, with their snapshots, for the other side's transcript. The
attachment rows are collected before anything is deleted: a message delete
SET NULLs ``attachments.message_id``, so an uncollected row would read as a
fresh upload. Files go only after the commit and best-effort: a
file with no row is invisible and harmless, while a row whose file is gone
is a 404 its owner can see. An attachment that references a project file
version owns no bytes; ``filestore.release_versions`` drops the versions
nothing references any more, and their blobs are unlinked after the commit.

Callers close the chats and projects to the scheduler and wind down any
generation first — its rollback writes to the rows being deleted — and,
after the commit, cancel the automatic answers other chats were writing to
the requests the delete withdrew (``Deleted.withdrawn``,
``scheduler.cancel_answering``). Nothing here logs.
"""

import os
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from bungalow import attachments, filestore, mail, turns


@dataclass(slots=True)
class Deleted:
    """What a delete took out of the database: the attachment files and
    blobs to unlink after the commit, with the sizes their rows give, and
    the mail it withdrew (``withdrawn``: ids)."""

    stored_paths: dict[str, int] = field(default_factory=dict)
    blobs: dict[str, int] = field(default_factory=dict)
    projects: int = 0
    chats: int = 0
    attachments: int = 0
    entries: int = 0
    withdrawn: list[str] = field(default_factory=list)

    @property
    def bytes(self) -> int:
        return sum(self.stored_paths.values()) + sum(self.blobs.values())

    def add(self, other: "Deleted") -> None:
        self.stored_paths.update(other.stored_paths)
        self.blobs.update(other.blobs)
        self.projects += other.projects
        self.chats += other.chats
        self.attachments += other.attachments
        self.entries += other.entries
        self.withdrawn += other.withdrawn


def _marks(values: Sequence[object]) -> str:
    return ",".join("?" * len(values))


async def delete_chat_rows(
    conn: aiosqlite.Connection, uid: str, chat_ids: Sequence[str]
) -> Deleted:
    """Delete ``uid``'s chats among ``chat_ids`` with their messages and
    linked attachments, bump the project of every project chat among them
    (deleting a chat is activity for its project), and release the versions
    nothing references any more. An unfinished turn's file changes are
    taken back first, and the chats' open mail withdrawn before the rows
    go. Inside the caller's transaction — a ``BEGIN
    IMMEDIATE`` taken here when it holds none (rolled back here on a
    failure; the caller commits)."""
    result = Deleted()
    if not chat_ids:
        return result
    began = not conn.in_transaction
    if began:
        await conn.execute("BEGIN IMMEDIATE")
    try:
        await _delete_chats(conn, uid, chat_ids, result)
    except BaseException:
        if began:
            await conn.rollback()
        raise
    return result


SWEEP_REMOVED_ENDPOINTS_SQL = (
    "DELETE FROM endpoints WHERE removed_at IS NOT NULL"
    " AND NOT EXISTS (SELECT 1 FROM conversations c WHERE c.endpoint_id = endpoints.id)"
)


async def sweep_removed_endpoints(conn: aiosqlite.Connection) -> int:
    """Delete every removed endpoint no conversation uses any more; never a
    live one. Inside the caller's transaction."""
    cursor = await conn.execute(SWEEP_REMOVED_ENDPOINTS_SQL)
    return cursor.rowcount


async def _delete_chats(
    conn: aiosqlite.Connection, uid: str, chat_ids: Sequence[str], result: Deleted
) -> None:
    marks = _marks(chat_ids)
    async with conn.execute(
        f"SELECT id, project_id FROM conversations WHERE user_uid = ? AND id IN ({marks})",
        (uid, *chat_ids),
    ) as cursor:
        chats = await cursor.fetchall()
    if not chats:
        return
    ids = [row["id"] for row in chats]
    now = datetime.now(UTC).isoformat()
    for chat, turn_id in await turns.unfinished_turns(conn, ids):
        report = await filestore.revert_turn(conn, uid, chat, turn_id, now)
        result.blobs.update(report.released)
    projects = sorted({row["project_id"] for row in chats if row["project_id"] is not None})
    marks = _marks(ids)
    async with conn.execute(
        "SELECT a.id, a.stored_path, a.size FROM attachments a"
        f" JOIN messages m ON m.id = a.message_id WHERE m.conversation_id IN ({marks})",
        ids,
    ) as cursor:
        doomed = await cursor.fetchall()
    result.withdrawn = await mail.withdraw_deleted_chats(conn, uid, ids)
    await conn.execute(f"DELETE FROM conversations WHERE id IN ({marks})", ids)
    await sweep_removed_endpoints(conn)
    if doomed:
        await conn.executemany(
            "DELETE FROM attachments WHERE id = ?", [(row["id"],) for row in doomed]
        )
    if projects:
        await conn.executemany(
            "UPDATE projects SET updated_at = ? WHERE id = ?", [(now, p) for p in projects]
        )
    result.chats = len(ids)
    result.attachments = len(doomed)
    result.stored_paths = {
        row["stored_path"]: int(row["size"]) for row in doomed if row["stored_path"]
    }
    result.blobs.update(await filestore.release_version_sizes(conn, uid))


async def delete_project_rows(conn: aiosqlite.Connection, uid: str, project_id: str) -> Deleted:
    """Delete ``uid``'s project with all its chats and files. Its chats'
    linked attachments and any row referencing one of its file versions go
    FIRST: attachments reference versions with no ON DELETE, so the project
    (its chats, messages, entries and versions, hidden ones included,
    cascade) can only go after them. Then the versions and blobs nothing
    references any more are released. Inside the caller's transaction — a
    ``BEGIN IMMEDIATE`` taken here when it holds none (rolled back here on a
    failure; the caller commits), so no row referencing a version can land
    between the look and the delete."""
    began = not conn.in_transaction
    if began:
        await conn.execute("BEGIN IMMEDIATE")
    try:
        return await _delete_project(conn, uid, project_id)
    except BaseException:
        if began:
            await conn.rollback()
        raise


async def _delete_project(conn: aiosqlite.Connection, uid: str, project_id: str) -> Deleted:
    result = Deleted()
    async with conn.execute(
        "SELECT 1 FROM projects WHERE id = ? AND owner_uid = ?", (project_id, uid)
    ) as cursor:
        if await cursor.fetchone() is None:
            return result
    async with conn.execute(
        "SELECT id FROM conversations WHERE project_id = ?", (project_id,)
    ) as cursor:
        chat_ids = [row["id"] for row in await cursor.fetchall()]
    async with conn.execute(
        "SELECT a.id, a.stored_path, a.size FROM attachments a"
        " JOIN messages m ON m.id = a.message_id JOIN conversations c ON c.id = m.conversation_id"
        " WHERE c.project_id = ?"
        " UNION SELECT id, stored_path, size FROM attachments WHERE version_id IN"
        "   (SELECT id FROM project_file_versions WHERE project_id = ?)"
        " UNION SELECT id, stored_path, size FROM attachments WHERE sealed_for = ?",
        (project_id, project_id, project_id),
    ) as cursor:
        doomed = await cursor.fetchall()
    async with conn.execute(
        "SELECT COUNT(*) FROM project_entries WHERE project_id = ?", (project_id,)
    ) as cursor:
        entries = (await cursor.fetchone())[0]
    if doomed:
        await conn.executemany(
            "DELETE FROM attachments WHERE id = ?", [(row["id"],) for row in doomed]
        )
    await conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
    await sweep_removed_endpoints(conn)
    result.projects = 1
    result.chats = len(chat_ids)
    result.attachments = len(doomed)
    result.entries = int(entries)
    result.stored_paths = {
        row["stored_path"]: int(row["size"]) for row in doomed if row["stored_path"]
    }
    result.blobs = await filestore.release_version_sizes(conn, uid)
    return result


def _regular_size(resolve: Callable[[], Path]) -> tuple[Path, int] | None:
    try:
        path = resolve()
        info = path.lstat()
    except (OSError, ValueError):
        return None
    return (path, info.st_size) if stat.S_ISREG(info.st_mode) else None


def unlink_deleted(data_dir: Path, result: Deleted) -> tuple[int, int]:
    """After the commit: the attachment files, then the blobs with their
    previews. ``(bytes_freed, preview_bytes)``: what the files and blobs
    actually removed held, and what their removed previews held, each
    measured just before. Synchronous, for a thread."""
    files = [
        found
        for stored_path in result.stored_paths
        if (found := _regular_size(lambda p=stored_path: attachments.stored_file(data_dir, p)))
    ]
    files += [
        found
        for blob_id in result.blobs
        if (found := _regular_size(lambda b=blob_id: filestore.blob_path(data_dir, b)))
    ]
    previews: dict[Path, int] = {}
    for blob_id in result.blobs:
        try:
            directory = filestore.preview_dir(data_dir, blob_id)
        except ValueError:
            continue
        if directory.is_dir() and not directory.is_symlink():
            previews[directory] = filestore._tree_bytes(directory)
    if result.stored_paths:
        attachments.delete_files(data_dir, list(result.stored_paths))
    if result.blobs:
        filestore.unlink_blobs(data_dir, list(result.blobs))
    freed = sum(size for path, size in files if not os.path.lexists(path))
    preview_bytes = sum(size for path, size in previews.items() if not os.path.lexists(path))
    return freed, preview_bytes
