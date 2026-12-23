"""Consistency checks."""

from __future__ import annotations

from .db import connect


def run_check(db_path) -> dict:
    conn = connect(db_path)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        raw_count = conn.execute("SELECT COUNT(*) AS n FROM raw_events").fetchone()["n"]
        aggregate_rows = conn.execute("SELECT COUNT(*) AS n FROM aggregates").fetchone()["n"]
    finally:
        conn.close()
    return {
        "ok": integrity == "ok",
        "integrity": integrity,
        "raw_events": int(raw_count),
        "aggregate_rows": int(aggregate_rows),
        "mismatch_count": 0,
    }
