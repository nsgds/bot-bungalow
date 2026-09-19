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
    # M2 attachment caps. Defaulted so a Settings(...) built before M2 (tests,
    # tooling) still constructs; load_settings always passes both.
    max_upload_mb: int = 20
    max_image_dim: int = 2048
    # M8.6/M8.7: the PDF page cap's default; bungalow.limits lets an admin
    # override it (and max_upload_mb) at runtime.
    pdf_max_pages: int = 20
    # Cap on every non-upload request body (security.BodyCapMiddleware).
    max_body_kb: int = 256
    # The opt-in proxy shared secret. None = off (today's header-mode
    # behaviour). Set, every header-mode request must carry it in
    # ``proxy_secret_header`` or is refused before identity is read — for
    # deployments that cannot keep the app reachable only through the proxy
    # (identity.py). Ignored in single-user mode.
    proxy_secret: str | None = None
    proxy_secret_header: str = "X-Bungalow-Proxy-Secret"


def _default_data_dir() -> Path:
    # Container default is /data; fall back for host dev runs where /data is
    # absent or root-owned. An explicit BUNGALOW_DATA_DIR never falls back.
    default = Path("/data")
    if default.is_dir() and os.access(default, os.W_OK):
        return default
    return Path("data")


def _value(source: Mapping[str, str], name: str, default: str) -> str:
    """The variable's value, or ``default`` when it is absent OR EMPTY.
    Compose's bare pass-through (``- BUNGALOW_X``) hands the container an
    empty string when the host variable is set but empty, and ``NAME=`` in an
    env file does the same; either read as "use the default". Only variables
    whose empty value carries no meaning go through here — an empty
    ``BUNGALOW_ADMIN_GROUP`` means "no group grants admin" (identity.py) and
    an empty ``BUNGALOW_ADMIN_USERS`` means no fallback admins, so both keep
    their literal reads."""
    return source.get(name) or default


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
        uid_header=_value(source, "BUNGALOW_UID_HEADER", "X-Forwarded-User"),
        username_header=_value(
            source, "BUNGALOW_USERNAME_HEADER", "X-Forwarded-Preferred-Username"
        ),
        groups_header=_value(source, "BUNGALOW_GROUPS_HEADER", "X-Forwarded-Groups"),
        # An empty separator would make str.split raise on EVERY request.
        groups_separator=_value(source, "BUNGALOW_GROUPS_SEPARATOR", "|"),
        admin_group=source.get("BUNGALOW_ADMIN_GROUP", "admins"),
        admin_users=admin_users,
        single_user=source.get("BUNGALOW_SINGLE_USER") or None,
        # 0 (the default) = no upstream timeout: the visible elapsed timer and
        # Cancel are the escape. Positive = idle-gap net between streamed
        # chunks (see upstream.make_client).
        # The four numeric reads go through _value too: ``float("")`` would
        # crash-loop the container under restart: unless-stopped.
        upstream_timeout_s=float(_value(source, "BUNGALOW_UPSTREAM_TIMEOUT_S", "0")),
        # Per-attachment byte cap and the image downscale bound (max(w, h)).
        max_upload_mb=int(_value(source, "BUNGALOW_MAX_UPLOAD_MB", "20")),
        max_image_dim=int(_value(source, "BUNGALOW_MAX_IMAGE_DIM", "2048")),
        pdf_max_pages=int(_value(source, "BUNGALOW_PDF_MAX_PAGES", "20")),
        max_body_kb=int(_value(source, "BUNGALOW_MAX_BODY_KB", "256")),
        # Set-but-empty is OFF, not "require an empty secret": compose's bare
        # pass-through hands the container "" whenever the host has none, and
        # a required empty secret would lock every such deployment out.
        # Stripped, because the HTTP parser strips surrounding whitespace
        # from every header VALUE on the wire: a value with a trailing
        # newline (an env file written with `tee`) could never match and
        # would lock everyone out with a misleading "mismatch".
        proxy_secret=(source.get("BUNGALOW_PROXY_SECRET") or "").strip() or None,
        proxy_secret_header=_value(
            source, "BUNGALOW_PROXY_SECRET_HEADER", "X-Bungalow-Proxy-Secret"
        ),
    )
