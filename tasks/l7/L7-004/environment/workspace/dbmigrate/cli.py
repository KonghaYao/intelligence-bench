"""Command line interface for dbmigrate."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .discovery import MigrationError
from .runner import up
from .status import status, verify


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dbmigrate")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("status", "up", "verify"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--db", default="app.db")
        cmd.add_argument("--migrations", default="migrations")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    db_path = Path(args.db)
    migrations_dir = Path(args.migrations)
    try:
        if args.command == "up":
            applied = up(db_path, migrations_dir)
            if applied:
                print("applied: " + ",".join(str(v) for v in applied))
            else:
                print("up to date")
            return 0
        if args.command == "status":
            return status(db_path, migrations_dir)
        if args.command == "verify":
            return verify(db_path, migrations_dir)
    except (MigrationError, OSError, ValueError) as exc:
        print(f"MIGRATION_ERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # sqlite3 errors and unexpected failures
        print(f"MIGRATION_ERROR: {exc}", file=sys.stderr)
        return 1
    parser.error(f"unknown command: {args.command}")
    return 2
