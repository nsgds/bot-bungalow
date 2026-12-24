"""A full disk, whatever it comes dressed as: SQLite's own word for it, an
I/O error of its journal files, or the system's. A request that meets one is
507 ``disk_full``; reads need no disk and go on."""

import errno
import shutil
import sqlite3
from pathlib import Path
from typing import Any

MESSAGE = "The server's disk is full, so nothing was saved. Tell the admin."
# With less than this free, SQLite can't grow or create its -wal and -shm
# files, and says so as an I/O error or a database it can't open.
NEARLY_NOTHING = 1024 * 1024


def disk_full(exc: BaseException, data_dir: Path) -> bool:
    if isinstance(exc, sqlite3.Error):
        code = (getattr(exc, "sqlite_errorcode", None) or 0) & 0xFF
        if code == sqlite3.SQLITE_FULL:
            return True
        if code not in (sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN):
            return False
        return nothing_left(data_dir)
    return isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT)


def nothing_left(data_dir: Path) -> bool:
    try:
        return shutil.disk_usage(data_dir).free < NEARLY_NOTHING
    except OSError:
        return False


def detail() -> dict[str, Any]:
    return {"error": "disk_full", "message": MESSAGE}
