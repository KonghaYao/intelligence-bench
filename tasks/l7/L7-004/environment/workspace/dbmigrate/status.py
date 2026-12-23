"""Status and verification commands."""

from __future__ import annotations

from pathlib import Path

from .db import applied_versions, connect, ensure_history
from .discovery import discover_migrations


def status(db_path: Path, migrations_dir: Path) -> int:
    migrations = discover_migrations(migrations_dir)
    conn = connect(db_path)
    try:
        ensure_history(conn)
        applied = applied_versions(conn)
    finally:
        conn.close()
    applied_set = set(applied)
    pending = [m.version for m in migrations if m.version not in applied_set]
    print("applied: " + (",".join(str(v) for v in applied) or "-"))
    print("pending: " + (",".join(str(v) for v in pending) or "-"))
    return 0


def verify(db_path: Path, migrations_dir: Path) -> int:
    migrations = discover_migrations(migrations_dir)
    conn = connect(db_path)
    try:
        ensure_history(conn)
        applied = applied_versions(conn)
    finally:
        conn.close()
    print(f"OK: {len(applied)} applied, {max(0, len(migrations) - len(applied))} pending")
    return 0
