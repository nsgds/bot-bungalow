"""Logging setup.

Logs carry metadata only: uid, conversation id, model, token counts, durations,
HTTP status. At the shipped log levels (INFO and up — ``configure_logging``'s
default; nothing in the repo lowers it) message content, reasoning, system
prompts, and attachment bytes stay out, error paths included: upstream error
bodies can echo the prompt back, so they are scrubbed/truncated before they
reach a logger (see bungalow.upstream.UpstreamRejected). DEBUG is outside the
rule: third-party loggers (aiosqlite among them) emit SQL statement parameters
— message content included — at that level. An endpoint URL's password is
masked in httpx's request lines (``UserinfoFilter``).
"""

import logging
import re

logger = logging.getLogger("bungalow")

# The password in a URL's userinfo (``scheme://user:password@host``): up to
# the authority's last ``@``, so a raw ``@`` in the password is masked too.
_USERINFO_PASSWORD = re.compile(r"(://[^/?#@\s:]*):[^/?#\s]+@")
PASSWORD_MASK = "****"


def mask_userinfo(text: str) -> str:
    """``text`` with the password of every URL in it replaced by ``****``;
    the username stays, so the admin can tell which credentials are set."""
    return _USERINFO_PASSWORD.sub(rf"\1:{PASSWORD_MASK}@", text)


class UserinfoFilter(logging.Filter):
    """Masks a URL's password in a record (httpx logs every request line,
    URL and all). The line itself is kept."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        masked = mask_userinfo(message)
        if masked != message:
            record.msg, record.args = masked, None
        return True


def configure_logging(level: int | str = logging.INFO) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # aiosqlite logs SQL parameters at DEBUG: never, whatever the root level.
    logging.getLogger("aiosqlite").setLevel(max(logging.INFO, logging.getLogger().level))
    httpx_logger = logging.getLogger("httpx")
    if not any(isinstance(f, UserinfoFilter) for f in httpx_logger.filters):
        httpx_logger.addFilter(UserinfoFilter())
