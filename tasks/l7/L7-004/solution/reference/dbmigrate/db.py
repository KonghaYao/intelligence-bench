"""SQLite connection, metadata history and integrity helpers."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

CREATE_HISTORY_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL,
    checksum TEXT
)
"""

CREATE_META_SQL = """
CREATE TABLE IF NOT EXISTS dbmigrate_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""


class StateError(Exception):
    """Raised when database metadata disagrees with migration files."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def ensure_history(conn: sqlite3.Connection) -> None:
    conn.execute(CREATE_HISTORY_SQL)


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def history_columns(conn: sqlite3.Connection) -> set[str]:
    if not table_exists(conn, "schema_migrations"):
        return set()
    rows = conn.execute("PRAGMA table_info(schema_migrations)").fetchall()
    return {str(row[1]) for row in rows}


def upgrade_history(conn: sqlite3.Connection) -> None:
    """Extend a legacy three-column history table without touching old rows."""
    columns = history_columns(conn)
    if "checksum" not in columns:
        conn.execute("ALTER TABLE schema_migrations ADD COLUMN checksum TEXT")
    conn.execute(CREATE_META_SQL)
    conn.execute(
        "INSERT OR REPLACE INTO dbmigrate_meta(key, value) VALUES ('schema_version', '2')"
    )


def read_applied(conn: sqlite3.Connection) -> list[dict]:
    if not table_exists(conn, "schema_migrations"):
        return []
    columns = history_columns(conn)
    checksum_expr = "checksum" if "checksum" in columns else "NULL AS checksum"
    rows = conn.execute(
        f"SELECT version, name, applied_at, {checksum_expr} "
        "FROM schema_migrations ORDER BY version ASC"
    ).fetchall()
    return [
        {
            "version": int(row["version"]),
            "name": str(row["name"]),
            "applied_at": str(row["applied_at"]),
            "checksum": row["checksum"],
        }
        for row in rows
    ]


def applied_versions(conn: sqlite3.Connection) -> list[int]:
    return [row["version"] for row in read_applied(conn)]


def record_applied(
    conn: sqlite3.Connection,
    version: int,
    name: str,
    checksum: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO schema_migrations(version, name, applied_at, checksum) "
        "VALUES (?, ?, ?, ?)",
        (version, name, utc_now(), checksum),
    )


def inspect_state(conn: sqlite3.Connection, migrations) -> tuple[list[dict], list[str]]:
    applied_rows = read_applied(conn)
    files_by_version = {m.version: m for m in migrations}
    errors: list[str] = []
    for row in applied_rows:
        migration = files_by_version.get(row["version"])
        if migration is None:
            errors.append(
                f"applied migration {row['version']} ({row['name']}) "
                "is missing from the migrations directory"
            )
            continue
        if row["name"] != migration.name:
            errors.append(
                f"migration {row['version']} name mismatch: recorded "
                f"{row['name']!r}, found {migration.name!r}"
            )
        if row["checksum"]:
            current = sha256_file(migration.path)
            if row["checksum"] != current:
                errors.append(
                    f"checksum mismatch for applied migration {row['version']} "
                    f"({migration.name})"
                )
    return applied_rows, errors
