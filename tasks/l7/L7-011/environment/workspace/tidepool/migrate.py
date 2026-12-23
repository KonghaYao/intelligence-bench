"""Schema initialization and migrations."""

from __future__ import annotations

import json
from pathlib import Path

from .db import connect


def migrate(db_path: str | Path) -> dict:
    conn = connect(db_path)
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
    finally:
        conn.close()
    return {"db": str(db_path), "schema_version": 0, "status": "ok"}


def main_print(db_path):
    print(json.dumps(migrate(db_path), sort_keys=True))
