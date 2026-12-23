"""Apply pending migrations inside a serialized SQLite transaction."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .db import (
    StateError,
    connect,
    ensure_history,
    inspect_state,
    record_applied,
    sha256_file,
    upgrade_history,
)
from .discovery import MigrationError, discover_migrations


def split_sql_statements(sql: str) -> list[str]:
    statements: list[str] = []
    buffer = ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            buffer = ""
            if statement:
                statements.append(statement)
    leftover = buffer.strip()
    if leftover:
        has_sql = any(
            line.strip() and not line.strip().startswith("--")
            for line in leftover.splitlines()
        )
        if has_sql:
            statements.append(leftover)
    return statements


def apply_migration_sql(conn: sqlite3.Connection, sql: str, path: Path) -> None:
    for statement in split_sql_statements(sql):
        try:
            conn.execute(statement)
        except sqlite3.Error as exc:
            raise MigrationError(f"migration {path.name} failed: {exc}") from exc


def up(db_path: Path, migrations_dir: Path) -> list[int]:
    migrations = discover_migrations(migrations_dir)
    files_by_version = {m.version: m for m in migrations}
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ensure_history(conn)
            upgrade_history(conn)
            applied_rows, errors = inspect_state(conn, migrations)
            if errors:
                raise StateError("; ".join(errors))

            for row in applied_rows:
                if not row["checksum"]:
                    migration = files_by_version[row["version"]]
                    conn.execute(
                        "UPDATE schema_migrations SET checksum = ? WHERE version = ?",
                        (sha256_file(migration.path), row["version"]),
                    )

            applied = {row["version"] for row in applied_rows}
            applied_now: list[int] = []
            for migration in migrations:
                if migration.version in applied:
                    continue
                sql = migration.path.read_text(encoding="utf-8")
                apply_migration_sql(conn, sql, migration.path)
                record_applied(
                    conn,
                    migration.version,
                    migration.name,
                    sha256_file(migration.path),
                )
                applied.add(migration.version)
                applied_now.append(migration.version)
            conn.execute("COMMIT")
            return applied_now
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()
