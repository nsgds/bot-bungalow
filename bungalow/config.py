"""Process configuration. Read from the environment exactly once, at app creation."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Settings:
    data_dir: Path
    uid_header: str
    username_header: str
    groups_header: str
    groups_separator: str
    admin_group: str
    admin_users: tuple[str, ...]
    single_user: str | None
    upstream_timeout_s: float


def _default_data_dir() -> Path:
    # Container default is /data; fall back for host dev runs where /data is
    # absent or root-owned. An explicit BUNGALOW_DATA_DIR never falls back.
    default = Path("/data")
    if default.is_dir() and os.access(default, os.W_OK):
        return default
    return Path("data")


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Build Settings from `env` (default: os.environ). Pure — creates no directories."""
    source = os.environ if env is None else env
    if "BUNGALOW_DATA_DIR" in source:
        data_dir = Path(source["BUNGALOW_DATA_DIR"])
    else:
        data_dir = _default_data_dir()
    admin_users = tuple(
        uid.strip() for uid in source.get("BUNGALOW_ADMIN_USERS", "").split(",") if uid.strip()
    )
    return Settings(
        data_dir=data_dir,
        uid_header=source.get("BUNGALOW_UID_HEADER", "X-Forwarded-User"),
        username_header=source.get("BUNGALOW_USERNAME_HEADER", "X-Forwarded-Preferred-Username"),
        groups_header=source.get("BUNGALOW_GROUPS_HEADER", "X-Forwarded-Groups"),
        groups_separator=source.get("BUNGALOW_GROUPS_SEPARATOR", "|"),
        admin_group=source.get("BUNGALOW_ADMIN_GROUP", "admins"),
        admin_users=admin_users,
        single_user=source.get("BUNGALOW_SINGLE_USER") or None,
        # 0 (the default) = no upstream timeout: the visible elapsed timer and
        # Cancel are the escape. Positive = idle-gap net between streamed
        # chunks (see upstream.make_client).
        upstream_timeout_s=float(source.get("BUNGALOW_UPSTREAM_TIMEOUT_S", "0")),
    )
