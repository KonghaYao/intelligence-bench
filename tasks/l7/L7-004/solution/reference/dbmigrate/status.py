"""Status and verification commands with integrity checks."""

from __future__ import annotations

import sys
from pathlib import Path

from .db import connect, inspect_state
from .discovery import discover_migrations


def _pending_versions(applied_rows: list[dict], migrations) -> list[int]:
    applied = {row["version"] for row in applied_rows}
    return [m.version for m in migrations if m.version not in applied]


def status(db_path: Path, migrations_dir: Path) -> int:
    migrations = discover_migrations(migrations_dir)
    conn = connect(db_path)
    try:
        applied_rows, errors = inspect_state(conn, migrations)
    finally:
        conn.close()
    applied = [row["version"] for row in applied_rows]
    pending = _pending_versions(applied_rows, migrations)
    print("applied: " + (",".join(str(v) for v in applied) or "-"))
    print("pending: " + (",".join(str(v) for v in pending) or "-"))
    if errors:
        print("INVALID_STATE: " + "; ".join(errors), file=sys.stderr)
        return 1
    return 0


def verify(db_path: Path, migrations_dir: Path) -> int:
    migrations = discover_migrations(migrations_dir)
    conn = connect(db_path)
    try:
        applied_rows, errors = inspect_state(conn, migrations)
    finally:
        conn.close()
    if errors:
        print("INVALID_STATE: " + "; ".join(errors), file=sys.stderr)
        return 1
    pending = _pending_versions(applied_rows, migrations)
    print(f"OK: {len(applied_rows)} applied, {len(pending)} pending")
    return 0
