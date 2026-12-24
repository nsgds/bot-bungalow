"""Which Host names are answered (``security.HostMiddleware``): a page whose
own name was re-pointed at the app's address is same-origin with it, and in
single-user mode every request is the admin."""

from pathlib import Path

import pytest
from conftest import make_settings
from test_auth import client_for

from bungalow.config import load_settings
from bungalow.security import host_allowed


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "LOCALHOST:8080",
        "localhost.",
        "app.localhost:8080",
        "127.0.0.1:8080",
        "192.168.1.20",
        "[::1]:8080",
        "[fd00::5]",
        "box.lan:8080",
    ],
)
def test_answered(host: str) -> None:
    assert host_allowed(host, {"box.lan"})


@pytest.mark.parametrize(
    "host",
    [
        "",
        "evil.example",
        "evil.example:8080",
        "localhost.evil.example",
        "notlocalhost",
        "127.0.0.1.evil.example",
        "127.1",
        "0x7f000001",
        "2130706433",
        "::1",
        "x.box.lan",
    ],
)
def test_refused(host: str) -> None:
    assert not host_allowed(host, {"box.lan"})


async def test_single_user_mode_refuses_a_foreign_name_on_every_path(tmp_path: Path) -> None:
    async with client_for(make_settings(tmp_path, single_user="me")) as client:
        rebound = {"Host": "evil.example:8080", "Sec-Fetch-Site": "same-origin"}
        for path in ("/api/me", "/api/admin/endpoints", "/openapi.json", "/"):
            refused = await client.get(path, headers=rebound)
            assert refused.status_code == 403, path
            assert refused.json()["detail"]["error"] == "host_not_allowed"
        added = await client.post(
            "/api/admin/endpoints", json={"name": "x", "base_url": "http://127.0.0.1:1/v1"},
            headers=rebound,
        )
        assert added.status_code == 403
        forwarded = {**rebound, "X-Forwarded-Host": "localhost"}
        assert (await client.get("/api/me", headers=forwarded)).status_code == 403
        assert (await client.get("/api/me", headers={"Host": "localhost:8080"})).json()["is_admin"]


async def test_header_mode_checks_the_name_only_once_told_which(tmp_path: Path) -> None:
    alice = {"X-Forwarded-User": "alice"}
    async with client_for(make_settings(tmp_path / "a")) as client:
        assert (await client.get("/api/me", headers=alice)).status_code == 200
    settings = make_settings(tmp_path / "b", allowed_hosts=("chat.example.org",))
    async with client_for(settings) as client:
        assert (await client.get("/api/me", headers=alice)).status_code == 403
        named = {**alice, "Host": "chat.example.org"}
        assert (await client.get("/api/me", headers=named)).status_code == 200


def test_the_list_is_read_from_the_environment() -> None:
    entries = " Box.LAN , chat.example.org.,, nas.lan:8080, :80, ::1, [fd00::5]:8080"
    env = {"BUNGALOW_ALLOWED_HOSTS": entries}
    listed = ("box.lan", "chat.example.org", "nas.lan", "::1", "fd00::5")
    assert load_settings(env).allowed_hosts == listed
    assert not host_allowed("", listed)
    assert load_settings({}).allowed_hosts == ()


@pytest.mark.parametrize("value", ["false", "False", "0", "no", " off "])
def test_a_word_meant_as_off_refuses_to_start(value: str) -> None:
    with pytest.raises(ValueError, match="BUNGALOW_SINGLE_USER"):
        load_settings({"BUNGALOW_SINGLE_USER": value})


@pytest.mark.parametrize("value", ["", "  ", "\n"])
def test_a_blank_single_user_is_off(value: str) -> None:
    assert load_settings({"BUNGALOW_SINGLE_USER": value}).single_user is None


def test_a_name_is_stripped() -> None:
    assert load_settings({"BUNGALOW_SINGLE_USER": " me "}).single_user == "me"
