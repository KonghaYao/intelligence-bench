"""Consistent retention cleanup."""

from __future__ import annotations

from .aggregate import bucket_end_for, bucket_sql, bucket_start_for, format_utc, parse_ts
from .db import connect


def cleanup(db_path, before: str) -> dict:
    cutoff_dt = parse_ts(before)
    cutoff = format_utc(cutoff_dt)
    cutoff_bucket = bucket_start_for(cutoff_dt)
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute("DELETE FROM raw_events WHERE ts_utc < ?", (cutoff,))
            deleted_events = int(cur.rowcount)
            cur = conn.execute(
                "DELETE FROM aggregates WHERE bucket_start <= ?", (cutoff_bucket,)
            )
            deleted_aggregates = int(cur.rowcount)
            end = bucket_end_for(cutoff_bucket)
            rows = conn.execute(
                f"""
                SELECT {bucket_sql("ts_utc")} AS bucket_start, metric,
                       COUNT(*) AS event_count, SUM(value) AS value_sum
                FROM raw_events
                WHERE ts_utc < ?
                GROUP BY 1, 2
                """,
                (end,),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "INSERT INTO aggregates(bucket_start, metric, event_count, value_sum) VALUES (?, ?, ?, ?)",
                    (
                        row["bucket_start"],
                        row["metric"],
                        int(row["event_count"]),
                        float(row["value_sum"] or 0.0),
                    ),
                )
            remaining = conn.execute("SELECT COUNT(*) AS n FROM raw_events").fetchone()["n"]
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return {
        "cutoff": cutoff,
        "deleted_events": deleted_events,
        "deleted_aggregates": deleted_aggregates,
        "remaining_events": int(remaining),
        "recomputed_buckets": len(rows),
    }
