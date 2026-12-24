"""Environment parsing: a variable that is PRESENT BUT EMPTY reads as its
default. Compose's bare pass-through hands the container an empty
string whenever the host variable is set but empty, and ``NAME=`` in an env
file does the same; before M5.1 the numeric four crash-looped the container
at app creation and an empty separator 500'd every authenticated request.

Two variables are NOT in the table: an empty ``BUNGALOW_ADMIN_GROUP``
means "no group grants admin" and an empty ``BUNGALOW_ADMIN_USERS`` means no
fallback admins — test_auth pins both. ``BUNGALOW_DATA_DIR`` is a path, so it
has its own test: empty reads as unset, and an explicit path never falls
back."""

import re
from pathlib import Path

import httpx
import pytest
from conftest import UID_HEADER, as_user, make_settings
from fake_openai import FakeOpenAI

from bungalow.config import Settings, load_settings
from bungalow.main import create_app

# (variable, attribute, default, a real value, what that value parses to)
EMPTY_MEANS_DEFAULT: list[tuple[str, str, object, str, object]] = [
    ("BUNGALOW_UID_HEADER", "uid_header", "X-Forwarded-User", "X-Uid", "X-Uid"),
    (
        "BUNGALOW_USERNAME_HEADER",
        "username_header",
        "X-Forwarded-Preferred-Username",
        "X-Name",
        "X-Name",
    ),
    ("BUNGALOW_GROUPS_HEADER", "groups_header", "X-Forwarded-Groups", "X-Groups", "X-Groups"),
    ("BUNGALOW_GROUPS_SEPARATOR", "groups_separator", "|", ",", ","),
    ("BUNGALOW_UPSTREAM_TIMEOUT_S", "upstream_timeout_s", 0.0, "30", 30.0),
    ("BUNGALOW_MAX_UPLOAD_MB", "max_upload_mb", 20, "5", 5),
    ("BUNGALOW_MAX_IMAGE_DIM", "max_image_dim", 2048, "1024", 1024),
    ("BUNGALOW_PDF_MAX_PAGES", "pdf_max_pages", 20, "7", 7),
    ("BUNGALOW_MAX_BODY_KB", "max_body_kb", 256, "64", 64),
    ("BUNGALOW_PROJECT_FILE_MAX_MB", "project_file_max_mb", 1024, "10", 10),
    ("BUNGALOW_PROJECT_QUOTA_MB", "project_quota_mb", 10240, "100", 100),
    ("BUNGALOW_MIN_FREE_DISK_MB", "min_free_disk_mb", None, "8192", 8192),
    # The header NAME defaults; the secret itself is off when empty
    # (test_auth pins that beside the other meaningful empties).
    (
        "BUNGALOW_PROXY_SECRET_HEADER",
        "proxy_secret_header",
        "X-Bungalow-Proxy-Secret",
        "X-Gate",
        "X-Gate",
    ),
]


@pytest.mark.parametrize(("name", "attr", "default", "value", "parsed"), EMPTY_MEANS_DEFAULT)
def test_empty_value_reads_as_default(
    name: str, attr: str, default: object, value: str, parsed: object
) -> None:
    assert getattr(load_settings(env={}), attr) == default
    assert getattr(load_settings(env={name: ""}), attr) == default
    # Control: a real value is still honoured, so the guard is not "always default".
    assert getattr(load_settings(env={name: value}), attr) == parsed


def test_every_variable_empty_at_once_builds_settings() -> None:
    # The exact shape of an env file full of bare ``NAME=`` lines.
    env = {name: "" for name, *_ in EMPTY_MEANS_DEFAULT}
    env["BUNGALOW_SINGLE_USER"] = ""
    env["BUNGALOW_ADMIN_USERS"] = ""
    env["BUNGALOW_PROXY_SECRET"] = ""
    settings = load_settings(env=env)
    assert settings.single_user is None
    assert settings.proxy_secret is None
    assert settings.admin_users == ()
    assert settings.max_body_kb == 256


def test_an_empty_data_dir_reads_as_unset_and_an_explicit_one_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert load_settings(env={"BUNGALOW_DATA_DIR": ""}).data_dir == load_settings(env={}).data_dir
    assert load_settings(env={"BUNGALOW_DATA_DIR": ""}).data_dir != Path("")
    assert load_settings(env={"BUNGALOW_DATA_DIR": "/nowhere/x"}).data_dir == Path("/nowhere/x")


def test_the_meaningful_empties_are_preserved() -> None:
    # Pinned here beside the table so nobody "completes" it with these two.
    settings = load_settings(env={"BUNGALOW_ADMIN_GROUP": "", "BUNGALOW_ADMIN_USERS": ""})
    assert settings.admin_group == ""
    assert settings.admin_users == ()


# --- request layer ----------------------------------------------------------
# A config-layer pin alone would pass a separator that parses fine and then
# explodes inside the identity dependency, so every header-related variable is
# also exercised through a real request.


async def _me(settings: Settings, headers: dict[str, str]) -> httpx.Response:
    application = create_app(settings, transport=FakeOpenAI().transport)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/me", headers=headers)


def _settings_from_env(tmp_path: Path, **env: str) -> Settings:
    loaded = load_settings(env={"BUNGALOW_DATA_DIR": str(tmp_path / "data"), **env})
    # Keep the test's admin group so the control below can grant admin.
    return make_settings(
        tmp_path / "data",
        uid_header=loaded.uid_header,
        username_header=loaded.username_header,
        groups_header=loaded.groups_header,
        groups_separator=loaded.groups_separator,
    )


@pytest.mark.parametrize(
    "name",
    [
        "BUNGALOW_UID_HEADER",
        "BUNGALOW_USERNAME_HEADER",
        "BUNGALOW_GROUPS_HEADER",
        "BUNGALOW_GROUPS_SEPARATOR",
    ],
)
async def test_identity_resolves_under_each_empty_header_setting(tmp_path: Path, name: str) -> None:
    settings = _settings_from_env(tmp_path, **{name: ""})
    # With no groups header: the separator path must not raise.
    response = await _me(settings, as_user("u-alice"))
    assert response.status_code == 200
    assert response.json() == {
        "uid": "u-alice",
        "username": "u-alice",
        "is_admin": False,
        "may_create_projects": True,
        "may_encrypt": False,
        "modes": {"project": False},
    }
    # With a groups header naming the admin group: the control that the
    # default separator really is in force and admin is still reachable.
    response = await _me(settings, as_user("u-alice", groups=["admins", "users"]))
    assert response.status_code == 200
    assert response.json()["is_admin"] is True


async def test_headerless_stays_401_with_defaults_restored(tmp_path: Path) -> None:
    # Fail-closed is untouched: restoring the default header NAME does not
    # admit a request that carries no identity.
    settings = _settings_from_env(tmp_path, BUNGALOW_UID_HEADER="")
    assert (await _me(settings, {})).status_code == 401
    assert (await _me(settings, {UID_HEADER: ""})).status_code == 401


# Read by config.py but deliberately not passed through by compose.yml: in the
# container the data is always /data, and any other path is off the volume.
NOT_IN_COMPOSE: frozenset[str] = frozenset({"BUNGALOW_DATA_DIR"})


def test_compose_passes_every_variable_config_reads() -> None:
    # compose.yml's environment is an allow-list: a variable missing from it
    # never reaches the container, however the operator sets it.
    root = Path(__file__).resolve().parent.parent
    read = set(re.findall(r'"(BUNGALOW_[A-Z0-9_]+)"', (root / "bungalow/config.py").read_text()))
    compose = (root / "compose.yml").read_text()
    passed = set(re.findall(r"^\s+- (BUNGALOW_[A-Z0-9_]+)\s*$", compose, re.MULTILINE))
    assert "BUNGALOW_MAX_TOOL_STEPS" in read  # control: the scan finds the reads
    assert read - NOT_IN_COMPOSE - passed == set()


def test_compose_rotates_the_container_log() -> None:
    # json-file's default never rotates; the block is read as compose lays it out.
    compose = (Path(__file__).resolve().parent.parent / "compose.yml").read_text()
    block = re.search(r"^    logging:\n((?:      .*\n)+)", compose, re.MULTILINE)
    assert block is not None
    body = block.group(1)
    assert re.search(r"^      driver: json-file$", body, re.MULTILINE)
    assert re.search(r'^        max-size: "10m"$', body, re.MULTILINE)
    assert re.search(r'^        max-file: "5"$', body, re.MULTILINE)
