"""Operator's commands, run beside the app or without it (in the container:
``docker compose exec bungalow python -m bungalow.maintenance …``), so nobody
needs a host ``sqlite3`` on files the container's root owns.

``backup FILE``: a consistent copy of the database, checked, while the app
runs. ``encrypted-projects``: who may create encrypted projects."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from bungalow.config import load_settings
from bungalow.db import db_path
from bungalow.encryption import SETTING_KEY


def _open(path: Path) -> sqlite3.Connection:
    # Never creates one: a mistyped data directory must not look like success.
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=30)


def backup(source: Path, target: Path) -> str | None:
    """Writes ``target``; returns why it couldn't, or None. An existing file
    is never overwritten, and a copy that fails its check is removed."""
    if target.exists():
        return f"{target} exists already"
    if not target.parent.is_dir():
        return f"{target.parent} is not a directory"
    try:
        with closing(_open(source)) as live, closing(sqlite3.connect(target)) as copy:
            live.backup(copy)
            found = copy.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.Error as exc:
        target.unlink(missing_ok=True)
        return f"the database could not be copied: {exc}"
    if found != "ok":
        target.unlink(missing_ok=True)
        return "the copy failed its integrity check"
    return None


def read_rule(source: Path) -> str:
    with closing(_open(source)) as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?", (SETTING_KEY,)
        ).fetchone()
    try:
        rule = json.loads(row[0]) if row is not None else {}
    except ValueError:
        rule = {}
    if isinstance(rule, dict) and rule.get("mode") == "all":
        return "everyone who may create projects"
    uids = rule.get("uids") if isinstance(rule, dict) else None
    if isinstance(uids, list) and rule.get("mode") == "allow" and uids:
        return "only " + ", ".join(map(str, uids))
    return "no one"


def write_rule(source: Path, rule: dict[str, object] | None) -> None:
    with closing(_open(source)) as conn, conn:
        if rule is None:
            conn.execute("DELETE FROM app_settings WHERE key = ?", (SETTING_KEY,))
            return
        conn.execute(
            "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
            " updated_at = excluded.updated_at",
            (SETTING_KEY, json.dumps(rule), datetime.now(UTC).isoformat()),
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bungalow.maintenance")
    commands = parser.add_subparsers(dest="command", required=True)
    copy = commands.add_parser("backup", help="copy the database to FILE while the app runs")
    copy.add_argument("file", type=Path)
    who = commands.add_parser(
        "encrypted-projects", help="show or set who may create encrypted projects"
    )
    who.add_argument("rule", nargs="?", choices=["all", "only", "off"])
    who.add_argument("uid", nargs="*", help="with 'only': the user ids")
    args = parser.parse_args(argv)
    source = db_path(load_settings().data_dir)
    if not source.is_file():
        print(f"no database at {source}", file=sys.stderr)
        return 1
    if args.command == "backup":
        problem = backup(source, args.file)
        if problem is not None:
            print(problem, file=sys.stderr)
            return 1
        print(f"{args.file}: {args.file.stat().st_size} bytes, integrity ok")
        return 0
    uids = [uid.strip() for uid in args.uid if uid.strip()]
    if (args.rule == "only") != bool(uids):
        parser.error("'only' takes at least one user id, and nothing else does")
    try:
        if args.rule == "all":
            write_rule(source, {"mode": "all"})
        elif args.rule == "only":
            write_rule(source, {"mode": "allow", "uids": uids})
        elif args.rule == "off":
            write_rule(source, None)
        print(f"Encrypted projects may be created by: {read_rule(source)}")
    except sqlite3.Error as exc:
        print(f"the setting could not be read or saved: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
