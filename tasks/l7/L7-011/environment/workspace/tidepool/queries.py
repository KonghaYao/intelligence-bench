"""Read-only query helpers."""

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
    days = {}
    rows = conn.execute("SELECT ts, value FROM raw_events").fetchall()
    for row in rows:
        dt = parse_ts(row["ts"])
        day = dt.date().isoformat()
        if day < from_day or day >= to_day:
            continue
        slot = days.setdefault(day, {"event_count": 0, "value_sum": 0.0})
        slot["event_count"] += 1
        slot["value_sum"] += float(row["value"])
    day_rows = [
        {
            "day": day,
            "event_count": int(values["event_count"]),
            "value_sum": float(values["value_sum"]),
        }
        for day, values in sorted(days.items())
    ]
    return {
        "from": from_day,
        "to": to_day,
        "days": day_rows,
        "total_events": sum(item["event_count"] for item in day_rows),
        "total_value": sum(item["value_sum"] for item in day_rows),
    }
