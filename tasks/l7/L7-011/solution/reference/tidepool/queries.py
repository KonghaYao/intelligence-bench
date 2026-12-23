"""Read-only query helpers using indexed UTC aggregates."""

from __future__ import annotations

from datetime import date

from .aggregate import format_utc, parse_ts


def query_buckets(conn, from_ts: str, to_ts: str) -> dict:
    start = format_utc(parse_ts(from_ts))
    end = format_utc(parse_ts(to_ts))
    rows = conn.execute(
        """
        SELECT bucket_start, metric, event_count, value_sum
        FROM aggregates
        WHERE bucket_start >= ? AND bucket_start < ?
        ORDER BY bucket_start, metric
        """,
        (start, end),
    ).fetchall()
    buckets = [
        {
            "bucket_start": row["bucket_start"],
            "metric": row["metric"],
            "event_count": int(row["event_count"]),
            "value_sum": float(row["value_sum"]),
        }
        for row in rows
    ]
    return {
        "from": from_ts,
        "to": to_ts,
        "buckets": buckets,
        "total_events": sum(item["event_count"] for item in buckets),
        "total_value": sum(item["value_sum"] for item in buckets),
    }


def query_daily(conn, from_day: str, to_day: str) -> dict:
    date.fromisoformat(from_day)
    date.fromisoformat(to_day)
    start = f"{from_day}T00:00:00.000000Z"
    end = f"{to_day}T00:00:00.000000Z"
    rows = conn.execute(
        """
        SELECT substr(bucket_start, 1, 10) AS day,
               SUM(event_count) AS event_count,
               SUM(value_sum) AS value_sum
        FROM aggregates
        WHERE bucket_start >= ? AND bucket_start < ?
        GROUP BY day
        ORDER BY day
        """,
        (start, end),
    ).fetchall()
    days = [
        {
            "day": row["day"],
            "event_count": int(row["event_count"]),
            "value_sum": float(row["value_sum"] or 0.0),
        }
        for row in rows
    ]
    return {
        "from": from_day,
        "to": to_day,
        "days": days,
        "total_events": sum(item["event_count"] for item in days),
        "total_value": sum(item["value_sum"] for item in days),
    }
