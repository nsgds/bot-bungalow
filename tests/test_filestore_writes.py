"""The store's shared write bodies and what a model's write computes with:
``choose_blob``, ``insert_entry``, ``insert_version``, ``copy_version`` and
``make_folders`` and their named refusals; the store-level delete body;
``write_text_blob`` (always written, checking the cancel flag and the
deadline before placing); ``resolve_for_write`` on every problem, a deep new
path and an existing file; and the pure text helpers — CRLF, mixed endings,
BOMs in both byte orders, bytes outside an edit left identical, append's
line break, each miss with its near-line hint."""

import codecs
import hashlib
import threading
import time
import tracemalloc
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
import pytest
from fastapi import FastAPI
from test_files_upload import add_folder, blob_files, execute, new_project, query
from test_project_attach import upload

from bungalow import filestore
from bungalow.db import connect, db_path
from bungalow.filestore import StoreRefused

NOW = "2026-09-29T00:00:00+00:00"


async def conn_for(app: FastAPI) -> aiosqlite.Connection:
    conn = await connect(db_path(app.state.settings.data_dir))
    await conn.execute("BEGIN IMMEDIATE")
    return conn


def placed(app: FastAPI, data: bytes) -> str:
    blob_id = filestore.new_id()
    assert filestore.write_text_blob(
        app.state.settings.data_dir,
        blob_id,
        data,
        deadline=time.monotonic() + 5,
        cancel=threading.Event(),
    )
    return blob_id


# --- choose_blob, the inserts and their refusals ----------------------------------


async def test_choose_blob_dedups_heals_and_refuses_new_bytes_past_the_quota(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    kept = await upload(client, project_id, b"known bytes", "a.txt")
    (known,) = (await query(app, "SELECT id FROM file_blobs"))[0]
    data_dir = app.state.settings.data_dir
    filestore.blob_path(data_dir, known).unlink()
    fresh = placed(app, b"known bytes")
    conn = await conn_for(app)
    try:
        sha = hashlib.sha256(b"known bytes").hexdigest()
        # A dedup is never refused for the quota, and heals a lost file.
        assert await filestore.choose_blob(
            conn, data_dir, uid="alice", blob_id=fresh, sha256=sha, size=11, quota=0, now=NOW
        ) == (known, True)
        assert filestore.blob_path(data_dir, known).read_bytes() == b"known bytes"
        other = placed(app, b"new!")
        with pytest.raises(StoreRefused) as refused:
            await filestore.choose_blob(
                conn,
                data_dir,
                uid="alice",
                blob_id=other,
                sha256=hashlib.sha256(b"new!").hexdigest(),
                size=4,
                quota=12,
                now=NOW,
            )
        assert (refused.value.code, refused.value.facts) == (
            "quota",
            {"used": 11, "quota": 12, "needed": 4},
        )
        await conn.rollback()
        await filestore.drop_if_rowless(conn, data_dir, other)
    finally:
        await conn.close()
    assert blob_files(app) == {known}
    assert kept["latest"]["size"] == 11


async def test_insert_entry_records_the_turn_and_refuses_by_name(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    conn = await conn_for(app)
    try:
        folder_id = await filestore.insert_entry(
            conn,
            project_id=project_id,
            uid="alice",
            parent_id=None,
            name="Notes",
            key="notes",
            kind="folder",
            now=NOW,
            created_turn_id="T",
        )
        plain = await filestore.insert_entry(
            conn,
            project_id=project_id,
            uid="alice",
            parent_id=folder_id,
            name="a.md",
            key="a.md",
            kind="file",
            now=NOW,
        )
        cursor = await conn.execute(
            "SELECT id, created_turn_id, created_parent_id, created_name FROM project_entries"
            " ORDER BY created_turn_id IS NULL"
        )
        assert [tuple(row) for row in await cursor.fetchall()] == [
            (folder_id, "T", None, "Notes"),
            (plain, None, None, None),
        ]
        for parent, key, code in (
            (None, "notes", "name_taken"),
            (filestore.new_id(), "b.md", "gone"),
        ):
            with pytest.raises(StoreRefused) as refused:
                await filestore.insert_entry(
                    conn,
                    project_id=project_id,
                    uid="alice",
                    parent_id=parent,
                    name=key,
                    key=key,
                    kind="file",
                    now=NOW,
                )
            assert refused.value.code == code
        monkeypatch.setattr(filestore, "ENTRIES_PER_PROJECT_MAX", 2)
        with pytest.raises(StoreRefused) as refused:
            await filestore.insert_entry(
                conn,
                project_id=project_id,
                uid="alice",
                parent_id=None,
                name="c",
                key="c",
                kind="file",
                now=NOW,
            )
        assert (refused.value.code, refused.value.facts) == (
            "too_many_entries",
            {"scope": "project"},
        )
    finally:
        await conn.close()


async def test_insert_version_numbers_records_provenance_and_refuses_at_the_caps(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"one", "a.md")
    (blob_id,) = (await query(app, "SELECT id FROM file_blobs"))[0]
    conn = await conn_for(app)
    try:
        version_id, number = await filestore.insert_version(
            conn,
            project_id=project_id,
            uid="alice",
            entry_id=entry["id"],
            blob_id=blob_id,
            size=3,
            action="edited",
            reader=filestore.text_reader("one"),
            now=NOW,
            conversation_id=None,
            turn_id="T",
            message_id="row",
            parent_version_id=entry["latest"]["id"],
            turn_base_version_id=entry["latest"]["id"],
        )
        assert number == 2
        cursor = await conn.execute(
            "SELECT action, reader, text_encoding, text_chars, turn_id, message_id,"
            " parent_version_id, turn_base_version_id, undone_at FROM project_file_versions"
            " WHERE id = ?",
            (version_id,),
        )
        assert tuple(await cursor.fetchone()) == (
            "edited",
            "text",
            "utf-8",
            3,
            "T",
            "row",
            entry["latest"]["id"],
            entry["latest"]["id"],
            None,
        )
        with pytest.raises(ValueError):
            await filestore.insert_version(
                conn,
                project_id=project_id,
                uid="alice",
                entry_id=entry["id"],
                blob_id=blob_id,
                size=3,
                action="removed",
                reader=filestore.text_reader("one"),
                now=NOW,
            )
        monkeypatch.setattr(filestore, "VERSIONS_PER_FILE_MAX", 2)
        with pytest.raises(StoreRefused) as refused:
            await filestore.insert_version(
                conn,
                project_id=project_id,
                uid="alice",
                entry_id=entry["id"],
                blob_id=blob_id,
                size=3,
                action="written",
                reader=filestore.text_reader("one"),
                now=NOW,
            )
        assert (refused.value.code, refused.value.facts) == (
            "too_many_versions",
            {"scope": "file"},
        )
        # A copy for a revert passes the caps; one that asks for them doesn't.
        copied, copied_number = await filestore.copy_version(
            conn, source_id=entry["latest"]["id"], action="reverted", now=NOW, caps=False
        )
        assert copied_number == 3
        with pytest.raises(StoreRefused) as refused:
            await filestore.copy_version(
                conn, source_id=entry["latest"]["id"], action="reverted", now=NOW
            )
        assert refused.value.code == "too_many_versions"
        with pytest.raises(StoreRefused) as refused:
            await filestore.copy_version(
                conn, source_id=filestore.new_id(), action="reverted", now=NOW, caps=False
            )
        assert refused.value.code == "gone"
        cursor = await conn.execute(
            "SELECT restored_from, blob_id FROM project_file_versions WHERE id = ?", (copied,)
        )
        assert tuple(await cursor.fetchone()) == (1, blob_id)
    finally:
        await conn.close()


async def test_make_folders_finds_or_creates_each_level(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await new_project(client)
    docs = await add_folder(app, project_id, "docs")
    await upload(client, project_id, b"x", "file.md", folder_id=docs)
    conn = await conn_for(app)
    try:
        innermost, created = await filestore.make_folders(
            conn,
            project_id=project_id,
            uid="alice",
            parent_id=None,
            missing=[("Docs", "docs"), ("a", "a"), ("b", "b")],
            now=NOW,
            created_turn_id="T",
        )
        assert len(created) == 2 and innermost == created[-1]
        assert await filestore.entry_path(conn, project_id, innermost) == "docs/a/b"
        again, none = await filestore.make_folders(
            conn,
            project_id=project_id,
            uid="alice",
            parent_id=docs,
            missing=[("a", "a"), ("b", "b")],
            now=NOW,
        )
        assert (again, none) == (innermost, [])
        cases: list[tuple[Any, list[tuple[str, str]], str]] = [
            (docs, [("file.md", "file.md"), ("x", "x")], "kind_conflict"),
            (filestore.new_id(), [("x", "x")], "gone"),
        ]
        for parent, missing, code in cases:
            with pytest.raises(StoreRefused) as refused:
                await filestore.make_folders(
                    conn,
                    project_id=project_id,
                    uid="alice",
                    parent_id=parent,
                    missing=missing,
                    now=NOW,
                )
            assert refused.value.code == code
        monkeypatch.setattr(filestore, "DEPTH_MAX", 3)
        with pytest.raises(StoreRefused) as refused:
            await filestore.make_folders(
                conn,
                project_id=project_id,
                uid="alice",
                parent_id=innermost,
                missing=[("c", "c")],
                now=NOW,
            )
        assert refused.value.code == "too_deep"
    finally:
        await conn.close()


async def test_the_store_level_delete_body(app: FastAPI, client: httpx.AsyncClient) -> None:
    """``delete_entries`` is the Files delete's body: unsent rows dropped and
    named, entries gone with their subtrees, blobs released with their sizes,
    the project bumped — in the caller's transaction; no ids, no change."""
    project_id = await new_project(client)
    docs = await add_folder(app, project_id, "docs")
    a = await upload(client, project_id, b"alpha", "a.md", folder_id=docs)
    await execute(
        app,
        "INSERT INTO attachments (id, message_id, user_uid, kind, filename, mime, size,"
        " stored_path, token_estimate, created_at, version_id)"
        " VALUES ('chip', NULL, 'alice', 'text', 'docs/a.md', 'text/plain', 5, NULL, 1, 't', ?)",
        a["latest"]["id"],
    )
    await execute(app, "UPDATE projects SET updated_at = 't'")
    conn = await conn_for(app)
    try:
        assert await filestore.delete_entries(
            conn, project_id=project_id, uid="alice", entry_ids=[], now=NOW
        ) == filestore.EntriesDeleted()
        deleted = await filestore.delete_entries(
            conn, project_id=project_id, uid="alice", entry_ids=[docs], now=NOW
        )
        await conn.commit()
    finally:
        await conn.close()
    assert deleted.entries == 2
    assert deleted.dropped == [{"id": "chip", "filename": "docs/a.md"}]
    assert list(deleted.blobs.values()) == [5]
    assert await query(app, "SELECT COUNT(*) FROM project_entries") == [(0,)]
    assert await query(app, "SELECT updated_at FROM projects") == [(NOW,)]


# --- write_text_blob --------------------------------------------------------------------


def test_write_text_blob_places_the_bytes_before_any_row(tmp_path: Path) -> None:
    blob_id = filestore.new_id()
    cancel = threading.Event()
    assert filestore.write_text_blob(
        tmp_path, blob_id, b"hello", deadline=time.monotonic() + 5, cancel=cancel
    )
    path = filestore.blob_path(tmp_path, blob_id)
    assert path.read_bytes() == b"hello" and oct(path.stat().st_mode & 0o777) == "0o644"
    assert not filestore.part_path(tmp_path, blob_id).exists()
    # The part is exclusive: an id is never written twice.
    with pytest.raises(FileExistsError):
        filestore.part_path(tmp_path, blob_id).write_bytes(b"")
        filestore.write_text_blob(
            tmp_path, blob_id, b"again", deadline=time.monotonic() + 5, cancel=cancel
        )


@pytest.mark.parametrize("stop", ["cancel", "deadline"])
def test_write_text_blob_checks_cancel_and_deadline_before_placing(
    tmp_path: Path, stop: str
) -> None:
    blob_id = filestore.new_id()
    cancel = threading.Event()
    if stop == "cancel":
        cancel.set()
    deadline = time.monotonic() - 1 if stop == "deadline" else time.monotonic() + 5
    assert not filestore.write_text_blob(tmp_path, blob_id, b"x", deadline=deadline, cancel=cancel)
    assert not filestore.blob_path(tmp_path, blob_id).exists()
    assert not filestore.part_path(tmp_path, blob_id).exists()


async def test_a_user_delete_of_the_only_holder_between_write_and_commit_keeps_the_version(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """The bytes are written even when the person has them: a delete of the
    only version holding them between the runner and the commit still
    leaves the new version readable (the new blob gets its own row)."""
    project_id = await new_project(client)
    entry = await upload(client, project_id, b"same bytes", "a.md")
    new_blob = placed(app, b"same bytes")
    assert len(blob_files(app)) == 2  # written although the person has these bytes
    gone = await client.delete(
        f"/api/projects/{project_id}/entries/{entry['id']}",
        headers={"X-Forwarded-User": "alice", "Content-Type": "application/json"},
    )
    assert gone.status_code == 204
    target = await upload(client, project_id, b"other", "b.md")
    conn = await conn_for(app)
    data_dir = app.state.settings.data_dir
    try:
        chosen, deduped = await filestore.choose_blob(
            conn,
            data_dir,
            uid="alice",
            blob_id=new_blob,
            sha256=hashlib.sha256(b"same bytes").hexdigest(),
            size=10,
            quota=1 << 30,
            now=NOW,
        )
        assert (chosen, deduped) == (new_blob, False)
        await filestore.insert_version(
            conn,
            project_id=project_id,
            uid="alice",
            entry_id=target["id"],
            blob_id=chosen,
            size=10,
            action="written",
            reader=filestore.text_reader("same bytes"),
            now=NOW,
        )
        await conn.commit()
        await filestore.drop_if_rowless(conn, data_dir, new_blob)
    finally:
        await conn.close()
    assert filestore.blob_path(data_dir, new_blob).read_bytes() == b"same bytes"


# --- resolve_for_write ------------------------------------------------------------------


async def test_resolve_for_write_answers_every_problem_and_both_targets(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    project_id = await new_project(client)
    notes = await add_folder(app, project_id, "Notes")
    plan = await upload(client, project_id, b"plan", "Plan.md", folder_id=notes)
    db = await connect(db_path(app.state.settings.data_dir))

    async def resolve(raw: object) -> Any:
        return await filestore.resolve_for_write(db, project_id, "alice", raw)

    try:
        existing = await resolve("./notes/PLAN.md")
        assert isinstance(existing, filestore.WriteTarget) and existing.existing
        assert (existing.entry_id, existing.path, existing.name, existing.parent_id) == (
            plan["id"],
            "Notes/Plan.md",
            "Plan.md",
            notes,
        )
        assert existing.latest is not None and existing.latest["id"] == plan["latest"]["id"]
        deep = await resolve("notes/a/ b /c.md")
        assert isinstance(deep, filestore.WriteTarget) and not deep.existing
        assert (deep.parent_id, deep.missing, deep.name, deep.key, deep.path) == (
            notes,
            (("a", "a"), ("b", "b")),
            "c.md",
            "c.md",
            "Notes/a/b/c.md",
        )
        at_root = await resolve("/new.md")
        assert isinstance(at_root, filestore.WriteTarget)
        assert (at_root.parent_id, at_root.missing, at_root.path) == (None, (), "new.md")
        problems = {
            "": "root",
            "/": "root",
            "notes/../x": "goes_up",
            "notes/Plan.md/x.md": "through_file",
            "notes": "is_folder",
            "notes/new/": "is_folder",
            "notes/Plan.md/": "is_folder",
            "a\ud800": "bad_character",
            "x" * (filestore.PATH_MAX_CHARS + 1): "too_long",
            "/".join(["d"] * (filestore.PATH_SEGMENTS_MAX + 1)): "too_deep",
            "notes/ /\u200b": "invalid_name",
        }
        for raw, problem in problems.items():
            answer = await resolve(raw)
            assert isinstance(answer, filestore.Resolved), raw
            assert answer.problem == problem, (raw, answer)
        assert (await resolve(7)).problem == "not_text"
        folder_answer = await resolve("NOTES")
        assert folder_answer.entry is not None and folder_answer.entry.path == "Notes/"
        through = await resolve("notes/plan.md/x.md")
        assert through.found == "Notes/Plan.md"
        # Scoped by owner: bob's project path finds nothing of alice's.
        assert isinstance(
            await filestore.resolve_for_write(db, project_id, "bob", "notes/Plan.md"),
            filestore.WriteTarget,
        )
        foreign = await filestore.resolve_for_write(db, project_id, "bob", "notes/Plan.md")
        assert not foreign.existing and foreign.parent_id is None
    finally:
        await db.close()


# --- the text helpers -------------------------------------------------------------------


def test_a_crlf_edit_changes_only_the_matched_span() -> None:
    data = b"one\r\ntwo\r\nthree\r\n"
    tf = filestore.decode_for_edit(data, "utf-8")
    assert (tf.text_lf, tf.eol) == ("one\ntwo\nthree\n", "\r\n")
    raw, count = filestore.apply_edit(tf, "two\nthree", "2\n3\n4", False)
    assert count == 1
    assert filestore.encode_as(raw, "utf-8") == b"one\r\n2\r\n3\r\n4\r\n"
    # A span starting at a line break takes the whole CRLF.
    raw, _ = filestore.apply_edit(tf, "\ntwo", " and two", False)
    assert raw == "one and two\r\nthree\r\n"


def test_mixed_endings_stay_byte_exact_outside_the_span() -> None:
    data = b"a\r\nb\nc\r\nd\n\re\r\r\n"
    tf = filestore.decode_for_edit(data, "utf-8")
    assert tf.eol == "\r\n"  # three CRLF breaks against two bare ones
    raw, _ = filestore.apply_edit(tf, "c", "C", False)
    assert filestore.encode_as(raw, "utf-8") == b"a\r\nb\nC\r\nd\n\re\r\r\n"
    # What read_file shows of "e\r\r\n" is "e\r".
    assert tf.text_lf.endswith("e\r\n")
    raw, _ = filestore.apply_edit(tf, "e\r", "E", False)
    assert raw.endswith("\rE\r\n")
    # A replacement's own line breaks take the majority ending.
    raw, _ = filestore.apply_edit(tf, "b", "b1\nb2", False)
    assert filestore.encode_as(raw, "utf-8") == b"a\r\nb1\r\nb2\nc\r\nd\n\re\r\r\n"
    bare = filestore.decode_for_edit(b"a\nb\r\nc\n", "utf-8")
    assert bare.eol == "\n"


@pytest.mark.parametrize(
    ("encoding", "bom", "codec"),
    [
        ("utf-8-bom", codecs.BOM_UTF8, "utf-8"),
        ("utf-16", codecs.BOM_UTF16_LE, "utf-16-le"),
        ("utf-16", codecs.BOM_UTF16_BE, "utf-16-be"),
        ("utf-32", codecs.BOM_UTF32_LE, "utf-32-le"),
        ("utf-32", codecs.BOM_UTF32_BE, "utf-32-be"),
    ],
)
def test_an_edit_keeps_the_encoding_and_the_boms_byte_order(
    encoding: str, bom: bytes, codec: str
) -> None:
    text = "café\r\nüber \U0001f600\r\nend"
    data = bom + text.encode(codec)
    tf = filestore.decode_for_edit(data, encoding)
    assert tf.raw == text and tf.eol == "\r\n"
    raw, _ = filestore.apply_edit(tf, "über", "over", False)
    out = filestore.encode_as(raw, encoding, tf.byte_order)
    expected = bom + text.replace("über", "over").encode(codec)
    assert out == expected
    # Every byte before the span is the original's.
    at = data.index("über".encode(codec))
    assert out[:at] == data[:at]
    assert out.endswith("end".encode(codec))
    assert filestore.text_layout(data[:64], encoding) == filestore.TextLayout(
        "\r\n", tf.byte_order
    )


def test_new_text_is_utf8_without_a_bom_and_utf16_without_a_known_order_is_little_endian() -> None:
    assert filestore.encode_as("hé", "utf-8") == "hé".encode()
    assert filestore.encode_as("h", "utf-16") == codecs.BOM_UTF16_LE + b"h\x00"
    with pytest.raises(KeyError):
        filestore.encode_as("h", "latin-1")


def test_append_adds_a_line_break_first_when_the_file_lacks_one() -> None:
    crlf = filestore.decode_for_edit(b"one\r\ntwo", "utf-8")
    assert filestore.apply_append(crlf, "three\nfour\n") == "one\r\ntwo\r\nthree\r\nfour\r\n"
    ended = filestore.decode_for_edit(b"one\n", "utf-8")
    assert filestore.apply_append(ended, "two") == "one\ntwo"
    empty = filestore.decode_for_edit(b"", "utf-8")
    assert filestore.apply_append(empty, "first") == "first"


def test_every_miss_and_replace_all() -> None:
    tf = filestore.decode_for_edit(b"def f():\n    return  1\nx = 1\nx = 1\n", "utf-8")
    assert filestore.apply_edit(tf, "", "y", False) == filestore.EditMiss("empty")
    assert filestore.apply_edit(tf, "x = 1", "x = 1", False) == filestore.EditMiss("same")
    assert filestore.apply_edit(tf, "x = 1\r\n", "x = 1\n", False) == filestore.EditMiss("same")
    assert filestore.apply_edit(tf, "x = 1", "y", False) == filestore.EditMiss("many")
    assert filestore.apply_edit(tf, "x = 1", "y = 2", True) == (
        "def f():\n    return  1\ny = 2\ny = 2\n",
        2,
    )
    miss = filestore.apply_edit(tf, "return 1", "return 2", False)
    assert miss == filestore.EditMiss("none", near_line=2)
    assert filestore.apply_edit(tf, "absent", "y", False) == filestore.EditMiss("none")
    assert filestore.apply_edit(tf, "  \n ", "y", False) == filestore.EditMiss("none")


def test_a_replace_all_that_would_grow_past_the_limit_is_refused_before_it_is_built() -> None:
    tf = filestore.decode_for_edit(b"a\n" * (filestore.MIB // 2), "utf-8")
    tracemalloc.start()
    try:
        miss = filestore.apply_edit(tf, "a", "b" * 300, True, max_chars=filestore.MIB)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert miss == filestore.EditMiss("too_large")
    # Built whole, the result would be about 158 MB.
    assert peak < 4 * filestore.MIB
    # Within the limit it is built; a result that shrinks is never refused midway.
    small = filestore.decode_for_edit(b"a\r\nb\r\n" * 4, "utf-8")
    grown = filestore.apply_edit(small, "a\nb", "xyz\nw", True, max_chars=32)
    assert grown == ("xyz\r\nw\r\n" * 4, 4)
    assert filestore.apply_edit(small, "a\nb", "xyz\nw", True, max_chars=31) == (
        filestore.EditMiss("too_large")
    )
    assert filestore.apply_edit(small, "a\r\nb\r\n", "", True, max_chars=1) == ("", 4)
    # Longer than old but shorter than a CRLF match could be: settled at the end.
    breaks = filestore.decode_for_edit(b"\n\n" * 4, "utf-8")
    assert filestore.apply_edit(breaks, "\n\n", "x\n\n", True, max_chars=12) == ("x\n\n" * 4, 4)
    assert filestore.apply_edit(breaks, "\n\n", "x\n\n", True, max_chars=11) == (
        filestore.EditMiss("too_large")
    )


def test_a_second_match_ends_the_scan_when_one_is_required() -> None:
    calls: list[int] = []

    class Counted(str):
        def find(self, *args: Any) -> int:  # type: ignore[override]
            calls.append(1)
            return super().find(*args)

    text = "x = 1\n" * 1000
    tf = filestore.TextFile(text, Counted(text), (), "\n", "utf-8", None)
    assert filestore.apply_edit(tf, "x = 1", "y", False) == filestore.EditMiss("many")
    assert len(calls) == 2


def test_the_near_line_hint_counts_lines_across_collapsed_runs() -> None:
    text = "intro\n\n  first  line\n\tsecond\t line\n  third\n"
    tf = filestore.decode_for_edit(text.encode(), "utf-8")
    for old, line in (
        ("first line", 3),
        ("second line", 4),
        ("line second", 3),  # across the line break
        ("second first", None),
        ("first line\n second line\nthird", 3),
        ("\n  third  ", 5),
    ):
        miss = filestore.apply_edit(tf, old, "x", False)
        assert isinstance(miss, filestore.EditMiss) and miss.near_line == line, (old, miss)


def test_the_near_line_hint_stays_linear_on_repetitive_text() -> None:
    tf = filestore.decode_for_edit(b"a " * 500_000, "utf-8")
    started = time.monotonic()
    miss = filestore.apply_edit(tf, "a " * 30_000 + "b", "x", False)
    assert miss == filestore.EditMiss("none")
    assert time.monotonic() - started < 2


def test_text_ok_and_the_reader_of_a_written_version() -> None:
    assert filestore.text_ok("fine \U0001f600") is None
    assert filestore.text_ok("half \ud800") == "surrogate"
    assert filestore.text_ok("nul \x00") == "nul"
    reader = filestore.text_reader("%PDF-1.7 not a pdf", "utf-16")
    assert reader == filestore.Reader(
        "text", None, "Text", text_encoding="utf-16", text_chars=len("%PDF-1.7 not a pdf")
    )


def test_a_damaged_blob_does_not_decode() -> None:
    with pytest.raises(UnicodeDecodeError):
        filestore.decode_for_edit(b"\xff\xfe\x00", "utf-8")
    with pytest.raises(KeyError):
        filestore.decode_for_edit(b"x", "latin-1")
