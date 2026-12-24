"""Encrypted projects: guesses sent together, unlocks racing a password
change, what counts as activity, what a browser without the key is told, and
work that outlives the project."""

import asyncio
import contextlib
import threading
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from automatic_fixtures import RoutedFake
from conftest import as_user
from fastapi import FastAPI
from test_cleanup import cleanup, preview, stamp_project
from test_encrypted_files import files_under, png_bytes, put_ok
from test_encrypted_mail import (  # noqa: F401 (fixtures)
    App,
    canary,
    fake_openai,
    held_answer,
    lock,
    running,
)
from test_encrypted_projects import (  # noqa: F401 (fast_kdf: autouse)
    JSON,
    PASSWORD,
    allow,
    create,
    fast_kdf,
    https_client,
)

from bungalow import codec, crypto, encryption, filestore, keyring, serving


@pytest.fixture
async def web(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with await https_client(app) as c:
        yield c


ALICE = as_user("alice")
OTHER = "another battery staple horse"


def unlocking(client: httpx.AsyncClient, pid: str, password: str, uid: str = "alice") -> Any:
    return client.post(
        f"/api/projects/{pid}/unlock", json={"password": password}, headers=as_user(uid)
    )


async def vault(app: FastAPI, web: httpx.AsyncClient) -> str:
    await allow(app, "alice")
    return (await create(web)).json()["id"]


async def test_guesses_sent_together_are_counted_one_by_one(
    app: FastAPI, web: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = await vault(app, web)
    monkeypatch.setattr(encryption, "DERIVATIONS_PER_USER", 100)
    guesses = [f"wrong password {n:02}" for n in range(20)]
    answers = await asyncio.gather(*(unlocking(web, pid, guess) for guess in guesses))
    codes = [answer.status_code for answer in answers]
    assert codes.count(403) == encryption.FAILURES_PER_MINUTE
    assert codes.count(429) == 20 - encryption.FAILURES_PER_MINUTE
    assert (await unlocking(web, pid, PASSWORD)).status_code == 429


async def test_one_person_holds_only_so_many_places_in_the_queue(
    app: FastAPI, web: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = await vault(app, web)
    derived = 0
    go = threading.Event()  # the first holds the gate until everyone has asked
    real = crypto.derive_kek

    def counted(*args: Any) -> bytes:
        nonlocal derived
        derived += 1
        assert go.wait(10)
        return real(*args)

    monkeypatch.setattr(crypto, "derive_kek", counted)
    asked = [asyncio.create_task(unlocking(web, pid, PASSWORD)) for _ in range(12)]
    refused = 12 - encryption.DERIVATIONS_PER_USER
    while sum(task.done() for task in asked) < refused:
        await asyncio.sleep(0.01)
    go.set()
    codes = [(await task).status_code for task in asked]
    assert derived == codes.count(200) == encryption.DERIVATIONS_PER_USER
    assert codes.count(429) == refused
    assert not encryption._deriving
    assert (await unlocking(web, pid, PASSWORD)).status_code == 200


async def test_the_project_limit_comes_before_the_derivation(
    app: FastAPI, web: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bungalow.routes import projects

    await vault(app, web)
    monkeypatch.setattr(projects, "PROJECTS_PER_OWNER_MAX", 1)
    monkeypatch.setattr(crypto, "derive_kek", lambda *_: pytest.fail("derived"))
    assert (await create(web)).status_code == 422


async def test_an_old_password_unlock_cannot_outlive_the_change(
    app: FastAPI, web: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = await vault(app, web)
    real = encryption.open_wrap
    opened, go = asyncio.Event(), asyncio.Event()

    async def held(*args: Any) -> bytes:
        key = await real(*args)
        if not opened.is_set():
            opened.set()
            await go.wait()
        return key

    monkeypatch.setattr(encryption, "open_wrap", held)
    async with await https_client(app) as other:
        late = asyncio.create_task(unlocking(other, pid, PASSWORD))
        await opened.wait()
        changed = await web.put(
            f"/api/projects/{pid}/password", json={"old": PASSWORD, "new": OTHER}, headers=ALICE
        )
        assert changed.status_code == 200, changed.text
        go.set()
        assert (await late).status_code == 403
        path = f"/api/projects/{pid}/conversations"
        assert (await other.get(path, headers=ALICE)).status_code == 423
        assert (await web.get(path, headers=ALICE)).status_code == 200


async def test_of_two_changes_at_once_one_is_told_it_failed(
    app: FastAPI, web: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = await vault(app, web)
    real = encryption.open_wrap
    both = asyncio.Barrier(2)

    async def together(*args: Any) -> bytes:
        key = await real(*args)
        await both.wait()
        return key

    monkeypatch.setattr(encryption, "open_wrap", together)
    news = ["first new password", "second new password"]
    path = f"/api/projects/{pid}/password"
    answers = await asyncio.gather(
        *(web.put(path, json={"old": PASSWORD, "new": new}, headers=ALICE) for new in news)
    )
    codes = [answer.status_code for answer in answers]
    assert sorted(codes) == [200, 403]
    monkeypatch.setattr(encryption, "open_wrap", real)
    assert (await unlocking(web, pid, news[codes.index(200)])).status_code == 200
    assert (await unlocking(web, pid, news[codes.index(403)])).status_code == 403


async def test_only_what_a_person_does_there_keeps_it_unlocked(
    app: FastAPI, web: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = await vault(app, web)
    step = keyring.IDLE_SECONDS * 0.6
    real = keyring.keyring._clock
    ahead = 0.0
    monkeypatch.setattr(keyring.keyring, "_clock", lambda: real() + ahead)
    chats = f"/api/projects/{pid}/conversations"
    ahead += step
    assert (await web.get(chats, headers=ALICE)).status_code == 200  # control: this counts
    ahead += step
    (row,) = (await web.get("/api/projects", headers=ALICE)).json()
    assert row["locked"] is False
    assert (await web.get(f"/api/projects/{pid}", headers=ALICE)).json()["locked"] is False
    background = {**ALICE, "X-Bungalow-Background": "1"}
    assert (await web.get(chats, headers=background)).status_code == 200
    seen = await web.put(f"/api/projects/{pid}/files-seen", json={}, headers=background)
    assert seen.status_code == 200
    ahead += step
    assert (await web.get("/api/projects", headers=ALICE)).json()[0]["locked"] is True
    assert (await web.get(chats, headers=ALICE)).status_code == 423


async def test_who_an_answer_is_for_is_not_named_without_the_key(
    running: App, fake_openai: RoutedFake  # noqa: F811
) -> None:
    app, web = running
    pid, (planner, researcher), hold = await held_answer(app, web, fake_openai)
    try:
        async with await https_client(app) as keyless:
            shown = (await keyless.get("/api/projects/activity", headers=ALICE)).json()
            assert shown["projects"][pid]["running"]["for"]["id"] == planner
            stop = await keyless.post(
                f"/api/conversations/{researcher}/cancel", json={}, headers=ALICE
            )
            assert stop.status_code == 409 and stop.json()["detail"]["for"]["id"] == planner
            assert "Planner" not in str(shown) + stop.text
        with_key = await web.post(f"/api/conversations/{researcher}/cancel", json={}, headers=ALICE)
        assert with_key.json()["detail"]["for"]["title"] == "Planner"
    finally:
        hold.set()


async def test_work_that_outlives_the_project_never_writes_plain(
    app: FastAPI, web: httpx.AsyncClient
) -> None:
    pid = await vault(app, web)
    lease = keyring.Lease(pid, bytearray(crypto.new_key()))
    gone = await web.delete(f"/api/projects/{pid}", headers=ALICE | JSON)
    assert gone.status_code == 204, gone.text
    with pytest.raises(keyring.ProjectLocked):
        codec.seal(pid, "late words")
    keyring.hold(lease)
    try:
        assert crypto.is_sealed(codec.seal(pid, "late words"))
    finally:
        keyring.release_all()


async def test_a_lock_tells_every_open_page(app: FastAPI, web: httpx.AsyncClient) -> None:
    from bungalow.feed import feed

    pid = await vault(app, web)
    told: list[dict[str, Any]] = []
    real = feed.publish
    feed.publish = lambda uid, event, **more: (told.append(event), real(uid, event, **more))[1]  # type: ignore[method-assign]
    try:
        assert (await lock(web, pid)).status_code == 204
    finally:
        del feed.publish  # type: ignore[method-assign]
    assert {"type": "locked", "project": pid} in told


async def test_an_admin_cleanup_drops_the_projects_keys_as_its_owners_delete_does(
    app: FastAPI, web: httpx.AsyncClient
) -> None:
    pid = await vault(app, web)
    await stamp_project(app, pid)
    before = keyring.keyring.session_count()
    figures = await preview(web, "project", ["alice"])
    done = await cleanup(
        web, "project", ["alice"], count=figures["count"], cutoff=figures["cutoff"]
    )
    assert done.status_code == 200 and done.json()["deleted"] == 1, done.text
    assert keyring.keyring.session_count() == before - 1


async def test_a_picture_still_rendering_when_its_project_goes_is_never_stored_plain(
    app: FastAPI, web: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = await vault(app, web)
    image = await put_ok(web, pid, png_bytes((40, 30)), "p.png")
    base = f"/api/projects/{pid}/files/{image['id']}/versions/{image['latest']['id']}"
    # Held while it decodes: before the place it is written to is made.
    real = filestore._scratch
    rendering, go = threading.Event(), threading.Event()

    def slow(*args: Any) -> Any:
        rendering.set()
        assert go.wait(10)
        return real(*args)

    monkeypatch.setattr(filestore, "_scratch", slow)
    shown = asyncio.create_task(web.get(base + "/image", headers=ALICE))
    await asyncio.to_thread(rendering.wait, 10)
    gone = await web.delete(f"/api/projects/{pid}", headers=ALICE | JSON)
    assert gone.status_code == 204, gone.text
    go.set()
    with contextlib.suppress(Exception):
        await shown
    left = files_under(app.state.settings.data_dir / "cache")
    assert not [path for path in left if path.read_bytes().startswith(b"\x89PNG")]


async def test_a_picture_whose_project_goes_before_it_is_sent_is_refused_not_empty(
    app: FastAPI, web: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = await vault(app, web)
    image = await put_ok(web, pid, png_bytes((40, 30)), "p.png")
    base = f"/api/projects/{pid}/files/{image['id']}/versions/{image['latest']['id']}"
    assert (await web.get(base + "/image", headers=ALICE)).status_code == 200
    real = serving.file_response

    def gone(*args: Any, **more: Any) -> Any:
        response = real(*args, **more)
        encryption.end_unlocks(pid)
        return response

    monkeypatch.setattr(serving, "file_response", gone)
    refused = await web.get(base + "/image", headers=ALICE)
    assert refused.status_code == 423 and refused.json()["project_id"] == pid
