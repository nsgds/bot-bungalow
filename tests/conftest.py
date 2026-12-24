"""Shared fixtures: app on a tmp data dir, injected fake upstream, header
helpers, the seed_model and seed_prompt DB seeders, the Project Mode
switch, and small real image builders."""

import contextlib
import io
import shutil
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple
from uuid import uuid4

import httpx
import pytest
from fake_openai import FakeOpenAI
from fastapi import FastAPI
from PIL import Image

from bungalow import availability, keyring, reasoning
from bungalow.config import Settings
from bungalow.db import connect, db_path
from bungalow.main import create_app

# Test settings use the default header names; as_user()/as_admin() must match.
UID_HEADER = "X-Forwarded-User"
USERNAME_HEADER = "X-Forwarded-Preferred-Username"
GROUPS_HEADER = "X-Forwarded-Groups"
ADMIN_GROUP = "admins"
# The upload route's second CSRF gate (security.UPLOAD_HEADER): every
# multipart POST in the suites carries it unless a test is about its absence.
UPLOAD_HEADERS = {"X-Bungalow-Upload": "1"}


def make_settings(data_dir: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "data_dir": data_dir,
        "uid_header": UID_HEADER,
        "username_header": USERNAME_HEADER,
        "groups_header": GROUPS_HEADER,
        "groups_separator": "|",
        "admin_group": ADMIN_GROUP,
        "admin_users": (),
        "single_user": None,
        "upstream_timeout_s": 5.0,
        "max_upload_mb": 20,
        "max_image_dim": 2048,
        "max_body_kb": 256,
        # The floor's minimum; ``ample_disk`` keeps it from depending on
        # the test host's free space.
        "min_free_disk_mb": 4096,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def as_user(uid: str, username: str | None = None, groups: Sequence[str] = ()) -> dict[str, str]:
    """Identity headers for a request as ``uid`` (header-mode auth)."""
    headers = {UID_HEADER: uid, USERNAME_HEADER: username or uid}
    if groups:
        headers[GROUPS_HEADER] = "|".join(groups)
    return headers


def as_admin(uid: str = "admin", username: str | None = None) -> dict[str, str]:
    return as_user(uid, username, groups=[ADMIN_GROUP])


async def upload_attachment(
    client: httpx.AsyncClient,
    data: bytes,
    *,
    filename: str = "file.txt",
    uid: str = "alice",
    endpoint_id: str = "ep-1",
    model: str = "test-model",
) -> dict[str, Any]:
    """Upload ``data`` for ``uid`` against an enabled model and return the 201
    body ``{id, kind, filename, mime, size, token_estimate, context_length}``.
    For suites that need an upload to LINK (the send integration); the
    sniffing/caps matrix itself lives in test_attachments.py."""
    response = await client.post(
        "/api/attachments",
        files={"file": (filename, data, "application/octet-stream")},
        data={"endpoint_id": endpoint_id, "model": model},
        headers={**as_user(uid), **UPLOAD_HEADERS},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def seed_model(
    app: FastAPI,
    *,
    endpoint_id: str = "ep-1",
    model: str = "test-model",
    enabled: bool = True,
    base_url: str = "http://fake",
    api_key: str | None = None,
    vision: bool = False,
    context_length: int = 8192,
    max_output_tokens: int = 4096,
    preset: str = "always_on",
    reasoning_values: Mapping[str, Any] | None = None,
) -> None:
    """Insert an endpoint + model_settings row directly (admin API is exercised
    in test_admin.py; the other suites must not depend on it). ``vision``,
    ``context_length`` and ``max_output_tokens`` default to what the
    pre-M2 seeder produced, so existing callers see the same rows. The M3.5
    reasoning struct comes from ``preset`` (a ``bungalow.reasoning`` catalogue
    id; ``always_on`` = no control, plain requests — the pre-M3.5 rows'
    behaviour) or verbatim from ``reasoning_values`` (the five struct fields,
    validated), which wins when given. The endpoint row is reused when an
    earlier call created it (several models on one endpoint)."""
    values = (
        reasoning.validate_struct(reasoning_values)
        if reasoning_values is not None
        else reasoning.validate_struct(reasoning.preset_values(preset))
    ).columns()
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        now = datetime.now(UTC).isoformat()
        await db.execute(
            "INSERT OR IGNORE INTO endpoints (id, name, base_url, api_key, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (endpoint_id, "Test endpoint", base_url, api_key, now),
        )
        await db.execute(
            "INSERT INTO model_settings (id, endpoint_id, model, enabled, context_length,"
            " vision, max_output_tokens, reasoning_shape, reasoning_levels, reasoning_default,"
            " reasoning_fragments, resend_reasoning) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                uuid4().hex,
                endpoint_id,
                model,
                1 if enabled else 0,
                context_length,
                1 if vision else 0,
                max_output_tokens,
                values["reasoning_shape"],
                values["reasoning_levels"],
                values["reasoning_default"],
                values["reasoning_fragments"],
                values["resend_reasoning"],
            ),
        )
        await db.commit()
    finally:
        await db.close()


async def seed_prompt(
    app: FastAPI,
    *,
    name: str,
    body: str,
    owner_uid: str | None = None,
) -> str:
    """Insert a library row directly and return its id: ``owner_uid``
    None is a shared preset, a uid an owned custom — that user row is
    upserted first (``prompts.owner_uid`` references ``users``). The
    prompt routes themselves are exercised in test_prompts.py; other suites
    seed here so they do not depend on them."""
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        now = datetime.now(UTC).isoformat()
        if owner_uid is not None:
            await db.execute(
                "INSERT OR IGNORE INTO users (uid, username, is_seen_admin, last_seen)"
                " VALUES (?, ?, 0, ?)",
                (owner_uid, owner_uid, now),
            )
        prompt_id = uuid4().hex
        await db.execute(
            "INSERT INTO prompts (id, owner_uid, name, body, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (prompt_id, owner_uid, name, body, now, now),
        )
        await db.commit()
        return prompt_id
    finally:
        await db.close()


# --- M2 image builders -------------------------------------------------------
# Real encoded bytes from Pillow, so the sniffing tests exercise the same
# decoders production sees. Small by default: the suite must stay fast.


def image_bytes(
    fmt: str, size: tuple[int, int] = (4, 4), mode: str = "RGB", **save_kwargs: object
) -> bytes:
    """``fmt`` is a Pillow format name: PNG, JPEG, WEBP, GIF, BMP, TIFF, ..."""
    color: tuple[int, int, int] | int = (200, 30, 90) if mode == "RGB" else 128
    image = Image.new(mode, size, color)
    buffer = io.BytesIO()
    image.save(buffer, format=fmt, **save_kwargs)  # type: ignore[arg-type]
    return buffer.getvalue()


def png_bytes(size: tuple[int, int] = (4, 4)) -> bytes:
    return image_bytes("PNG", size)


def jpeg_bytes(size: tuple[int, int] = (4, 4)) -> bytes:
    return image_bytes("JPEG", size)


def exif_rotated_jpeg(size: tuple[int, int] = (8, 4), orientation: int = 6) -> bytes:
    """A JPEG whose EXIF Orientation tag says 'rotate 90° CW' (6) — the
    phone-photo case: pixels stored landscape, meant to display portrait.
    Correct handling yields an image of the transposed size."""
    image = Image.new("RGB", size, (10, 20, 30))
    exif = Image.Exif()
    exif[0x0112] = orientation
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", exif=exif.tobytes())
    return buffer.getvalue()


class DiskUsage(NamedTuple):
    total: int
    used: int
    free: int


AMPLE_FREE_BYTES = 1 << 50


@pytest.fixture(autouse=True)
def ample_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test sees a data disk with ``AMPLE_FREE_BYTES`` free, so the
    4 GB floor never meets the host's real free space; the low-disk tests
    fake their own figure over it."""
    usage = DiskUsage(2 * AMPLE_FREE_BYTES, AMPLE_FREE_BYTES, AMPLE_FREE_BYTES)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage)


@pytest.fixture(autouse=True)
def fresh_endpoint_activity() -> None:
    """Every test starts with no endpoint tails: tests share endpoint ids, and
    a generation ending in one must not make another's empty listing read as
    inconclusive."""
    availability.activity.reset()


@pytest.fixture(autouse=True)
def no_armed_chains() -> Iterator[None]:
    """Chain keys are process-wide: none outlives the test that armed it."""
    yield
    for found in keyring.armed():
        keyring.drop_chain(found.chain_id)


@pytest.fixture
def fake_openai() -> FakeOpenAI:
    return FakeOpenAI(models=["test-model"])


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path / "data")


async def set_project_mode(app: FastAPI, on: bool | None) -> None:
    """Write the switch's row directly, as the deploy's pre-insert does:
    ``True``/``False`` store ``on``/``off``, ``None`` deletes it (a fresh
    install). The admin route itself is exercised in test_modes.py."""
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        if on is None:
            await db.execute("DELETE FROM app_settings WHERE key = 'project_mode'")
        else:
            await db.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES ('project_mode', ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("on" if on else "off", datetime.now(UTC).isoformat()),
            )
        await db.commit()
    finally:
        await db.close()


@pytest.fixture
async def app(settings: Settings, fake_openai: FakeOpenAI) -> AsyncIterator[FastAPI]:
    """App with migrations run (lifespan entered), the fake upstream injected
    and Project Mode on (a new install starts with it off; the suites that
    are about that build their app with ``app_with(project_mode=…)``). The
    scheduler of automatic replies is not started: these suites are about
    what a person does (``app_with(automatic=True)`` starts it)."""
    application = create_app(settings, transport=fake_openai.transport, automatic=False)
    async with application.router.lifespan_context(application):
        await set_project_mode(application, True)
        yield application


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """In-process client. Use with the header helpers:
    ``await client.get("/api/me", headers=as_user("alice"))``."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


@contextlib.asynccontextmanager
async def app_with(
    tmp_path: Path,
    fake_openai: FakeOpenAI,
    *,
    project_mode: bool | None = True,
    automatic: bool = False,
    **overrides: Any,
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    """App + client on non-default settings, for suites that need a cap other
    than ``make_settings``'s defaults (settings are per-app and frozen).
    ``project_mode`` as for ``set_project_mode``: on like the ``app``
    fixture, ``False`` off, ``None`` a fresh install with no row;
    ``automatic`` starts the scheduler of automatic replies."""
    application = create_app(
        make_settings(tmp_path / "data", **overrides),
        transport=fake_openai.transport,
        automatic=automatic,
    )
    async with application.router.lifespan_context(application):
        await set_project_mode(application, project_mode)
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            yield application, c


def down_script(path: Path) -> str:
    """A down script's SQL, without the lines meant for the sqlite3 shell."""
    lines = path.read_text().splitlines()
    return "\n".join(line for line in lines if not line.startswith("."))
