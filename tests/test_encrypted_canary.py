"""The canary harness (E1 contract §10.1): a distinct canary per sealed
field, written through the real routes and background paths, then searched
for in every form in the data directory (database, WAL, everything else),
the temporary directory and the log output. An encrypted project leaves
zero hits; the control, the same run in a plain project, finds every one."""

import asyncio
import base64
import json
import logging
import os
import secrets
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import as_user, seed_model
from fastapi import FastAPI
from test_compaction import CompactFake
from test_encrypted_projects import PASSWORD, allow, https_client

from bungalow import crypto, encryption
from bungalow.streamhub import hub

FIELDS = (
    "project",
    "title",
    "prompt",
    "prompt_name",
    "content",
    "reasoning",
    "reply",
    "draft",
    "rename",
    "summary",
    "fork_title",
    "auto_title",
    "failed",
    "undone",
)
JSON = {"Content-Type": "application/json"}


@pytest.fixture
def fake_openai() -> CompactFake:
    return CompactFake(models=["test-model"])


@pytest.fixture(autouse=True)
def fast_kdf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        crypto.KdfParams, "fresh", classmethod(lambda cls: cls(8, 1, 1, b"\x05" * 16))
    )
    encryption._failures.clear()


def canaries() -> dict[str, str]:
    return {field: f'Zq{secrets.token_hex(5)}-{field}-ü"’' for field in FIELDS}


def forms(canary: str) -> list[bytes]:
    """Every way the canary could sit in a file or a log line."""
    raw = canary.encode()
    out = [
        raw,
        canary.encode("utf-16-le"),
        canary.encode("utf-16-be"),
        canary[:12].encode(),
        canary[:12].encode("utf-16-le"),
        json.dumps(canary).encode(),
        json.dumps(canary, ensure_ascii=False).encode(),
        urllib.parse.quote(canary).encode(),
        urllib.parse.quote_plus(canary).encode(),
        raw.hex().encode(),
        raw.hex().upper().encode(),
    ]
    for shift in range(3):
        encoded = base64.b64encode(b"\0" * shift + raw)
        start = (shift * 8 + 5) // 6 + 1
        out.append(encoded[start:-4])
        out.append(base64.urlsafe_b64encode(b"\0" * shift + raw)[start:-4])
    return out


def search(blobs: dict[str, bytes], marks: dict[str, str]) -> dict[str, list[str]]:
    hits: dict[str, list[str]] = {}
    lowered = {name: blob.lower() for name, blob in blobs.items()}
    for field, canary in marks.items():
        for form in forms(canary):
            for name, blob in blobs.items():
                if form in blob or form.lower() in lowered[name]:
                    hits.setdefault(field, []).append(name)
    return hits


def files_since(root: Path, since: float) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for dirpath, _dirs, names in os.walk(root, onerror=lambda _e: None):
        for name in names:
            path = Path(dirpath) / name
            try:
                stat = path.stat()
                if not path.is_file() or stat.st_mtime < since or stat.st_size > 64 << 20:
                    continue
                out[str(path)] = path.read_bytes()
            except OSError:
                continue
    return out


async def settle(client: httpx.AsyncClient, chat: str) -> dict[str, Any]:
    for _ in range(200):
        detail = (await client.get(f"/api/conversations/{chat}", headers=as_user("alice"))).json()
        if not detail.get("generating") and not hub.busy(chat):
            return detail
        await asyncio.sleep(0.02)
    raise AssertionError("generation did not settle")


async def write_everything(
    app: FastAPI, fake: CompactFake, web: httpx.AsyncClient, marks: dict[str, str], *, sealed: bool
) -> None:
    await seed_model(app)
    body: dict[str, Any] = {"name": marks["project"]}
    if sealed:
        body |= {"encrypted": True, "password": PASSWORD}
    project = await web.post("/api/projects", json=body, headers=as_user("alice"))
    assert project.status_code == 201, project.text
    pid = project.json()["id"]

    created = await web.post(
        "/api/conversations",
        json={
            "endpoint_id": "ep-1",
            "model": "test-model",
            "project_id": pid,
            "title": marks["title"],
            "system_prompt": {"name": marks["prompt_name"], "body": marks["prompt"]},
        },
        headers=as_user("alice"),
    )
    assert created.status_code == 201, created.text
    chat = created.json()["id"]
    fake.script_stream([{"reasoning_content": marks["reasoning"]}, marks["reply"]])
    sent = await web.post(
        f"/api/conversations/{chat}/messages",
        json={"content": marks["content"]},
        headers=as_user("alice"),
    )
    assert sent.status_code == 201, sent.text
    for i in (2, 3, 4):
        fake.script_stream([f"answer {i}"])
        assert (
            await web.post(
                f"/api/conversations/{chat}/messages",
                json={"content": f"question {i}"},
                headers=as_user("alice"),
            )
        ).status_code == 201
    fake.script(marks["summary"])
    compacted = await web.post(
        f"/api/conversations/{chat}/compact", headers=as_user("alice") | JSON
    )
    assert compacted.status_code == 202, compacted.text
    detail = await settle(web, chat)
    assert detail["summary"] is not None, "compaction wrote no summary"
    assert (
        await web.put(
            f"/api/conversations/{chat}/draft",
            json={"draft": marks["draft"]},
            headers=as_user("alice"),
        )
    ).status_code == 200
    last = detail["messages"][-1]["id"]
    forked = await web.post(
        f"/api/conversations/{chat}/fork",
        json={
            "at_message_id": last,
            "endpoint_id": "ep-1",
            "model": "test-model",
            "title": marks["fork_title"],
        },
        headers=as_user("alice"),
    )
    assert forked.status_code in (200, 201), forked.text

    assert (
        await web.put(
            f"/api/conversations/{chat}", json={"title": marks["rename"]}, headers=as_user("alice")
        )
    ).status_code == 200
    titled = await web.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model", "project_id": pid},
        headers=as_user("alice"),
    )
    other = titled.json()["id"]
    fake.script_stream(["fine"])
    assert (
        await web.post(
            f"/api/conversations/{other}/messages",
            json={"content": marks["auto_title"]},
            headers=as_user("alice"),
        )
    ).status_code == 201
    fake.script_stream(["to be undone"])
    assert (
        await web.post(
            f"/api/conversations/{other}/messages",
            json={"content": marks["undone"]},
            headers=as_user("alice"),
        )
    ).status_code == 201
    undone = await web.post(f"/api/conversations/{other}/undo", json={}, headers=as_user("alice"))
    assert undone.status_code == 200, undone.text
    assert undone.json()["draft"] == marks["undone"]

    failing = await web.post(
        "/api/conversations",
        json={"endpoint_id": "ep-1", "model": "test-model", "project_id": pid},
        headers=as_user("alice"),
    )
    failing_id = failing.json()["id"]
    fake.fail_status = 503
    failed = await web.post(
        f"/api/conversations/{failing_id}/messages",
        json={"content": marks["failed"], "stream": True},
        headers=as_user("alice"),
    )
    fake.fail_status = None
    assert json.dumps(marks["failed"])[1:-1] in failed.text
    back = (await web.get(f"/api/conversations/{failing_id}", headers=as_user("alice"))).json()
    assert back["draft"] == marks["failed"]


async def run(
    app: FastAPI, fake: CompactFake, caplog: pytest.LogCaptureFixture, *, sealed: bool
) -> tuple[dict[str, str], dict[str, list[str]]]:
    caplog.set_level(logging.DEBUG)
    if sealed:
        await allow(app, "alice")
    marks = canaries()
    started = time.time() - 1
    async with await https_client(app) as web:
        await write_everything(app, fake, web, marks, sealed=sealed)
    data_dir = app.state.settings.data_dir
    blobs = files_since(data_dir, 0)
    assert any(name.endswith("bungalow.db") for name in blobs)
    blobs |= {
        f"tmp:{name}": data
        for name, data in files_since(Path(tempfile.gettempdir()), started).items()
        if not name.startswith(str(data_dir))
    }
    blobs["log"] = caplog.text.encode()
    blobs["log-records"] = "\n".join(
        f"{r.getMessage()} {r.args!r}" for r in caplog.records
    ).encode()
    return marks, search(blobs, marks)


async def test_control_a_plain_project_shows_every_canary(
    app: FastAPI, fake_openai: CompactFake, caplog: pytest.LogCaptureFixture
) -> None:
    marks, hits = await run(app, fake_openai, caplog, sealed=False)
    assert set(hits) == set(marks), f"missing from the control: {set(marks) - set(hits)}"


async def test_an_encrypted_project_leaves_no_canary(
    app: FastAPI, fake_openai: CompactFake, caplog: pytest.LogCaptureFixture
) -> None:
    _marks, hits = await run(app, fake_openai, caplog, sealed=True)
    # The project's name is stored plain (migration 032): in the database only.
    named = hits.pop("project", [])
    assert named and all(Path(name).name.startswith("bungalow.db") for name in named), named
    assert hits == {}
