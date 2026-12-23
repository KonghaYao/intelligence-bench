"""Aggregate/raw consistency verification."""

from __future__ import annotations

from .aggregate import bucket_sql
from .db import connect


def run_check(db_path) -> dict:
    conn = connect(db_path)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        raw_count = conn.execute("SELECT COUNT(*) AS n FROM raw_events").fetchone()["n"]
        aggregate_rows = conn.execute("SELECT COUNT(*) AS n FROM aggregates").fetchone()["n"]
        duplicates = conn.execute(
            "SELECT COUNT(*) AS n FROM (SELECT event_id FROM raw_events GROUP BY event_id HAVING COUNT(*) > 1)"
        ).fetchone()["n"]
        recomputed = {}
        for row in conn.execute(
            f"""
            SELECT {bucket_sql("ts_utc")} AS bucket_start, metric,
                   COUNT(*) AS event_count, SUM(value) AS value_sum
            FROM raw_events
            GROUP BY 1, 2
            """
        ):
            recomputed[(row["bucket_start"], row["metric"])] = (
                int(row["event_count"]),
                float(row["value_sum"] or 0.0),
            )
        stored = {}
        for row in conn.execute(
            "SELECT bucket_start, metric, event_count, value_sum FROM aggregates"
        ):
            stored[(row["bucket_start"], row["metric"])] = (
                int(row["event_count"]),
                float(row["value_sum"]),
            )
    finally:
        conn.close()

    mismatches = []
    for key in sorted(set(recomputed) | set(stored)):
        expected = recomputed.get(key)
        actual = stored.get(key)
        if expected is None or actual is None:
            mismatches.append({"key": list(key), "expected": expected, "actual": actual})
            continue
        if expected[0] != actual[0] or abs(expected[1] - actual[1]) > 1e-6:
            mismatches.append({"key": list(key), "expected": expected, "actual": actual})
    ok = integrity == "ok" and int(duplicates) == 0 and not mismatches
    return {
        "ok": ok,
        "integrity": integrity,
        "raw_events": int(raw_count),
        "aggregate_rows": int(aggregate_rows),
        "duplicate_event_ids": int(duplicates),
        "mismatch_count": len(mismatches),
        "recomputed_buckets": len(recomputed),
        "examples": mismatches[:5],
    }
