"""Versioned, repeatable schema migrations."""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from .aggregate import bucket_sql
from .db import connect

SCHEMA_VERSION = 2
_DDL_CHECKSUM = hashlib.sha256(b"tidepool-schema-v2").hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _user_tables(conn):
    return {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def migrate(db_path: str | Path) -> dict:
    path = Path(db_path)
    existed_nonempty = path.is_file() and path.stat().st_size > 0
    conn = connect(path)
    applied_flag = False
    try:
        tables = _user_tables(conn)
        current_version = 0
        if "schema_migrations" in tables:
            row = conn.execute(
                "SELECT MAX(version) AS v FROM schema_migrations"
            ).fetchone()
            current_version = int(row["v"] or 0)
        if current_version >= SCHEMA_VERSION and "batches" in tables:
            return {
                "db": str(db_path),
                "schema_version": current_version,
                "status": "up-to-date",
                "applied": False,
            }
        if existed_nonempty and tables:
            backup_path = Path(str(path) + ".pre-migrate.bak")
            if not backup_path.exists():
                shutil.copy2(path, backup_path)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS raw_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL,
                    gateway TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    ts_utc TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    value REAL NOT NULL,
                    batch_id TEXT NOT NULL,
                    ingested_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS aggregates (
                    bucket_start TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    event_count INTEGER NOT NULL,
                    value_sum REAL NOT NULL,
                    PRIMARY KEY (bucket_start, metric)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ingest_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS batches (
                    batch_id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    event_count INTEGER NOT NULL,
                    accepted_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL,
                    checksum TEXT NOT NULL
                )
                """
            )
            duplicates = conn.execute(
                "SELECT COUNT(*) AS n FROM (SELECT event_id FROM raw_events GROUP BY event_id HAVING COUNT(*) > 1)"
            ).fetchone()["n"]
            if duplicates:
                conn.execute(
                    """
                    DELETE FROM raw_events
                    WHERE id NOT IN (SELECT MIN(id) FROM raw_events GROUP BY event_id)
                    """
                )
                conn.execute("DELETE FROM aggregates")
                conn.execute(
                    f"""
                    INSERT INTO aggregates(bucket_start, metric, event_count, value_sum)
                    SELECT {bucket_sql("ts_utc")}, metric, COUNT(*), SUM(value)
                    FROM raw_events GROUP BY 1, 2
                    """
                )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_raw_event_id ON raw_events(event_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_raw_ts_utc_metric ON raw_events(ts_utc, metric)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_batches_fingerprint ON batches(fingerprint)"
            )
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at, checksum) VALUES (?, ?, ?)",
                (SCHEMA_VERSION, _now(), _DDL_CHECKSUM),
            )
            conn.execute("COMMIT")
            applied_flag = True
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return {
        "db": str(db_path),
        "schema_version": SCHEMA_VERSION,
        "status": "migrated",
        "applied": applied_flag,
    }


def main_print(db_path):
    print(json.dumps(migrate(db_path), sort_keys=True))
