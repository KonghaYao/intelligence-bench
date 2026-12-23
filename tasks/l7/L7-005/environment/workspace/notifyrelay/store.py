"""SQLite event queue for notifyrelay."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    recipient TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(db_path: str) -> sqlite3.Connection:
    path = Path(db_path)
    if path.parent and str(path.parent) != ".":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def validate_event(event: dict, source: str = "") -> None:
    if not isinstance(event, dict):
        raise ValueError(f"{source}: event must be a JSON object")
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not event_id.strip():
        raise ValueError(f"{source}: event_id must be a non-empty string")
    event_type = event.get("type")
    if not isinstance(event_type, str) or not event_type.strip():
        raise ValueError(f"{source}: type must be a non-empty string")
    recipient = event.get("recipient")
    if not isinstance(recipient, str) or not recipient.strip():
        raise ValueError(f"{source}: recipient must be a non-empty string")
    payload = event.get("payload")
    if payload is None:
        event["payload"] = {}
    elif not isinstance(payload, dict):
        raise ValueError(f"{source}: payload must be an object")


def ingest_events(conn: sqlite3.Connection, events) -> int:
    count = 0
    now = utc_now()
    for event, source in events:
        validate_event(event, source)
        conn.execute(
            "INSERT OR REPLACE INTO events "
            "(event_id, event_type, recipient, payload, status, attempts, updated_at) "
            "VALUES (?, ?, ?, ?, 'pending', 0, ?)",
            (
                event["event_id"],
                event["type"],
                event["recipient"],
                json.dumps(event, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        count += 1
    conn.commit()
    return count


def pending_events(conn: sqlite3.Connection, limit: int | None = None) -> list[sqlite3.Row]:
    sql = "SELECT * FROM events WHERE status = 'pending' ORDER BY rowid"
    params: tuple = ()
    if limit is not None:
        sql += " LIMIT ?"
        params = (int(limit),)
    return conn.execute(sql, params).fetchall()


def mark_status(
    conn: sqlite3.Connection,
    event_id: str,
    status: str,
    attempts: int | None = None,
) -> None:
    if attempts is None:
        conn.execute(
            "UPDATE events SET status = ?, updated_at = ? WHERE event_id = ?",
            (status, utc_now(), event_id),
        )
    else:
        conn.execute(
            "UPDATE events SET status = ?, attempts = ?, updated_at = ? WHERE event_id = ?",
            (status, int(attempts), utc_now(), event_id),
        )
    conn.commit()


def status_summary(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        "SELECT status, COUNT(*) AS n FROM events GROUP BY status"
    ).fetchall()
    counts = {str(row["status"]): int(row["n"]) for row in rows}
    counts["total"] = sum(counts.values())
    return counts
