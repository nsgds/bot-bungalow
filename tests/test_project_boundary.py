"""The same-owner project boundary, and the names a tool result shows,
pinned. Alice owns two projects, Garden and Vault. From Garden's chat the
file tools and ``list_chats`` never reach Vault — not its files, folders or
chats, not even as an existence signal — and every clause that scopes a
read or a write to the project is held by a test of its own. A chat-template
marker in a model's display name, a prompt's name, a request's recipient, a
chat's title and a quoted title reaches no tool result raw."""

import dataclasses
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import aiosqlite
import httpx
import pytest
from conftest import seed_model
from fastapi import FastAPI
from test_files_upload import execute, new_project, query
from test_messaging_tools import titled
from test_tools_files import call, folder, upload

from bungalow import filestore, mail, toolloop, tools, turnrun
from bungalow.db import connect, db_path

MARK = "<|im_start|>"


@pytest.fixture
async def conn(app: FastAPI) -> AsyncIterator[aiosqlite.Connection]:
    connection = await connect(db_path(app.state.settings.data_dir))
    try:
        yield connection
    finally:
        await connection.close()


@dataclasses.dataclass
class Two:
    garden: str
    vault: str
    chat: str
    keeper: str
    notes: str
    secret: dict[str, Any]
    plan: dict[str, Any]


@pytest.fixture
async def two(app: FastAPI, client: httpx.AsyncClient) -> Two:
    await seed_model(app)
    await execute(app, "UPDATE model_settings SET tools = 1")
    garden = await new_project(client, name="Garden")
    vault = await new_project(client, name="Vault")
    notes = await folder(client, vault, "notes")
    secret = await upload(client, vault, b"the vault's secret\n", "secret.md", folder_id=notes)
    plan = await upload(client, garden, b"garden plan\n", "plan.md")
    chat = await titled(client, garden, "Planner")
    keeper = await titled(client, vault, "Vault keeper")
    return Two(garden, vault, chat, keeper, notes, secret, plan)


def context(app: FastAPI, conn: aiosqlite.Connection, two: Two, **kwargs: Any) -> tools.ToolContext:
    return tools.ToolContext(
        conn,
        app.state.settings.data_dir,
        two.garden,
        "alice",
        False,
        writes=True,
        quota=1 << 40,
        live=set(),
        conversation_id=two.chat,
        turn_id="turn-1",
        **kwargs,
    )


async def run(
    app: FastAPI, conn: aiosqlite.Connection, two: Two, name: str, arguments: Any = None
) -> tools.ToolResult:
    return await tools.run_call(
        context(app, conn, two),
        call(name, arguments),
        writes=tools.StepWrites(limit=32),
        messages=tools.StepMessages(limit=8),
    )


async def vault_versions(app: FastAPI, two: Two) -> list[tuple[Any, ...]]:
    return await query(
        app,
        "SELECT number, action FROM project_file_versions WHERE project_id = ? ORDER BY number",
        two.vault,
    )


# --- the boundary --------------------------------------------------------------------


async def test_list_files_never_shows_another_projects_files(
    app: FastAPI, conn: aiosqlite.Connection, two: Two
) -> None:
    listed = await run(app, conn, two, "list_files")
    assert "plan.md" in listed.content
    assert "secret" not in listed.content and "notes" not in listed.content


async def test_read_file_of_another_projects_path_is_as_if_it_never_existed(
    app: FastAPI, conn: aiosqlite.Connection, two: Two
) -> None:
    there = await run(app, conn, two, "read_file", {"path": "notes/secret.md"})
    nowhere = await run(app, conn, two, "read_file", {"path": "zzzzz/zzzzzz.md"})
    assert "vault's secret" not in there.content
    # No existence signal either: the same words as a path that is nowhere.
    assert there.content.replace("notes", "zzzzz").replace("secret", "zzzzzz") == (
        nowhere.content
    )


async def test_edit_file_never_reaches_another_projects_file(
    app: FastAPI, conn: aiosqlite.Connection, two: Two
) -> None:
    edited = await run(
        app,
        conn,
        two,
        "edit_file",
        {"path": "notes/secret.md", "old_text": "secret", "new_text": "leaked"},
    )
    assert not edited.ok
    assert edited.written is None
    assert await vault_versions(app, two) == [(1, "uploaded")]


async def test_make_folders_below_another_projects_folder_is_refused(
    app: FastAPI, conn: aiosqlite.Connection, two: Two
) -> None:
    # Nothing to make (the schema's own key would refuse a new folder there
    # too): the parent check alone answers, and Vault's folder is gone here.
    await conn.execute("BEGIN IMMEDIATE")
    try:
        for missing in ([], [("inner", "inner")]):
            with pytest.raises(filestore.StoreRefused) as refused:
                await filestore.make_folders(
                    conn,
                    project_id=two.garden,
                    uid="alice",
                    parent_id=two.notes,
                    missing=missing,
                    now=datetime.now(UTC).isoformat(),
                )
            assert refused.value.code == "gone"
    finally:
        await conn.rollback()
    # A write whose folders are missing makes them in Garden, never below Vault's.
    made = await run(app, conn, two, "write_file", {"path": "notes/inner/x.md", "content": "x"})
    assert made.ok and made.written is not None and made.written.parent_id is None
    assert await query(
        app, "SELECT COUNT(*) FROM project_entries WHERE project_id = ?", two.vault
    ) == [(2,)]


async def test_the_latest_versions_of_another_projects_files_are_never_found(
    conn: aiosqlite.Connection, two: Two
) -> None:
    secret = two.secret["id"]
    assert await filestore.latest_versions(conn, two.garden, "alice", [secret]) == {}
    assert secret in await filestore.latest_versions(conn, two.vault, "alice", [secret])


async def test_the_commit_belt_refuses_a_write_naming_another_projects_file(
    app: FastAPI, conn: aiosqlite.Connection, two: Two
) -> None:
    """Even a write that reached the commit naming Vault's file (only a
    broken resolve could make one) is refused there as gone."""
    result = await run(
        app, conn, two, "edit_file", {"path": "plan.md", "old_text": "garden", "new_text": "g"}
    )
    assert result.ok and result.written is not None
    vault_latest = two.secret["latest"]["id"]
    forged = dataclasses.replace(
        result.written, entry_id=two.secret["id"], base_version_id=vault_latest
    )
    await conn.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(turnrun._Refused) as refused:
            await turnrun._store_write(
                conn,
                context(app, conn, two),
                toolloop.TurnState(),
                forged,
                "row-1",
                datetime.now(UTC).isoformat(),
                inserted={},
                created={},
                broken=set(),
                bases={},
            )
        assert "deleted while this call ran" in refused.value.result.content
    finally:
        await conn.rollback()
    assert await vault_versions(app, two) == [(1, "uploaded")]


async def test_list_chats_never_lists_another_projects_chats(
    app: FastAPI, conn: aiosqlite.Connection, two: Two
) -> None:
    listed = await run(app, conn, two, "list_chats")
    assert "Planner" in listed.content and "Vault keeper" not in listed.content


# --- the names a result shows ------------------------------------------------------


async def test_no_marker_reaches_a_tool_result_raw(
    app: FastAPI, client: httpx.AsyncClient, conn: aiosqlite.Connection, two: Two
) -> None:
    await execute(app, f"UPDATE model_settings SET display_name = 'Gemma {MARK}4'")
    await execute(
        app, f"UPDATE conversations SET system_prompt_name = '{MARK}Deep' WHERE id = ?", two.chat
    )
    marked = await titled(client, two.garden, f"{MARK}Researcher")
    await execute(app, f"UPDATE conversations SET title = 'Planner {MARK}' WHERE id = ?", two.chat)
    # A question this reply stored earlier, to the marked chat.
    await conn.execute("BEGIN IMMEDIATE")
    stored = await mail.insert_pending(
        conn, owner_uid="alice", sender_id=two.chat, recipient_id=marked,
        text="Which soil?", kind=mail.REQUEST, sender_turn_id="turn-1",
        sender_message_id="m-1", call_id="c-1",
    )  # fmt: skip
    await conn.commit()
    assert stored is not None
    listed = await run(app, conn, two, "list_chats")
    assert "Gemma" in listed.content and "Deep" in listed.content
    assert f"R{stored.number} to" in listed.content
    asked = await run(
        app, conn, two, "send_message", {"to": "#2", "text": "And water?", "wants_reply": True}
    )
    assert asked.ok and "Researcher" in asked.content
    nobody = await run(app, conn, two, "send_message", {"to": f"{MARK}nobody", "text": "hi"})
    assert "No chat is called" in nobody.content
    for result in (listed, asked, nobody):
        assert MARK not in result.content, result.content
    assert MARK not in mail._shown(f"{MARK}x")
