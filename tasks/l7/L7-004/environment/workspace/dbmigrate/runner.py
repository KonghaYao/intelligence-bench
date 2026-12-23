"""Apply pending migrations to a SQLite database."""

from __future__ import annotations

from pathlib import Path

from .db import applied_versions, connect, ensure_history, record_applied
from .discovery import discover_migrations


def up(db_path: Path, migrations_dir: Path) -> list[int]:
    migrations = discover_migrations(migrations_dir)
    conn = connect(db_path)
    try:
        ensure_history(conn)
        applied = set(applied_versions(conn))
        applied_now: list[int] = []
        for migration in migrations:
            if migration.version in applied:
                continue
            sql = migration.path.read_text(encoding="utf-8")
            conn.executescript(sql)
            record_applied(conn, migration.version, migration.path.name)
            applied.add(migration.version)
            applied_now.append(migration.version)
        return applied_now
    finally:
        conn.close()
