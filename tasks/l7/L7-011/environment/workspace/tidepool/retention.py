"""Retention cleanup."""

from __future__ import annotations

from .aggregate import format_utc, parse_ts
from .db import connect


def cleanup(db_path, before: str) -> dict:
    cutoff = format_utc(parse_ts(before))
    conn = connect(db_path)
    try:
        cur = conn.execute("DELETE FROM raw_events WHERE ts_utc < ?", (cutoff,))
        deleted_events = cur.rowcount
        cur = conn.execute("DELETE FROM aggregates WHERE bucket_start < ?", (cutoff,))
        deleted_aggregates = cur.rowcount
        remaining = conn.execute("SELECT COUNT(*) AS n FROM raw_events").fetchone()["n"]
    finally:
        conn.close()
    return {
        "cutoff": cutoff,
        "deleted_events": int(deleted_events),
        "deleted_aggregates": int(deleted_aggregates),
        "remaining_events": int(remaining),
    }
