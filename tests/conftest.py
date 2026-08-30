"""Shared fixtures: app on a tmp data dir, injected fake upstream, header
helpers, and the seed_model DB seeder."""

from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fake_openai import FakeOpenAI
from fastapi import FastAPI

from bungalow.config import Settings
from bungalow.db import connect, db_path
from bungalow.main import create_app

# Test settings use the default header names; as_user()/as_admin() must match.
UID_HEADER = "X-Forwarded-User"
USERNAME_HEADER = "X-Forwarded-Preferred-Username"
GROUPS_HEADER = "X-Forwarded-Groups"
ADMIN_GROUP = "admins"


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


async def seed_model(
    app: FastAPI,
    *,
    endpoint_id: str = "ep-1",
    model: str = "test-model",
    enabled: bool = True,
    base_url: str = "http://fake",
    api_key: str | None = None,
) -> None:
    """Insert an endpoint + model_settings row directly (admin API is exercised
    in test_admin.py; the other suites must not depend on it)."""
    db = await connect(db_path(app.state.settings.data_dir))
    try:
        now = datetime.now(UTC).isoformat()
        await db.execute(
            "INSERT INTO endpoints (id, name, base_url, api_key, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (endpoint_id, "Test endpoint", base_url, api_key, now),
        )
        await db.execute(
            "INSERT INTO model_settings (id, endpoint_id, model, enabled, context_length)"
            " VALUES (?, ?, ?, ?, 8192)",
            (uuid4().hex, endpoint_id, model, 1 if enabled else 0),
        )
        await db.commit()
    finally:
        await db.close()


@pytest.fixture
def fake_openai() -> FakeOpenAI:
    return FakeOpenAI(models=["test-model"])


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path / "data")


@pytest.fixture
async def app(settings: Settings, fake_openai: FakeOpenAI) -> AsyncIterator[FastAPI]:
    """App with migrations run (lifespan entered) and the fake upstream injected."""
    application = create_app(settings, transport=fake_openai.transport)
    async with application.router.lifespan_context(application):
        yield application


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """In-process client. Use with the header helpers:
    ``await client.get("/api/me", headers=as_user("alice"))``."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c
