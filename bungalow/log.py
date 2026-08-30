"""Logging setup.

Logs carry metadata only: uid, conversation id, model, token counts, durations,
HTTP status. At the shipped log levels (INFO and up — ``configure_logging``'s
default; nothing in the repo lowers it) message content, reasoning, system
prompts, and attachment bytes stay out, error paths included: upstream error
bodies can echo the prompt back, so they are scrubbed/truncated before they
reach a logger (see bungalow.upstream.UpstreamRejected). DEBUG is outside the
rule: third-party loggers (aiosqlite among them) emit SQL statement parameters
— message content included — at that level (audit §3).
"""

import logging

logger = logging.getLogger("bungalow")


def configure_logging(level: int | str = logging.INFO) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
