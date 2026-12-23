"""UTC time normalization and aggregation helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

TS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def parse_ts(value: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timestamp must be a non-empty string")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime(TS_FORMAT)


def bucket_start_for(dt: datetime) -> str:
    utc = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    minute = (utc.minute // 5) * 5
    floored = utc.replace(minute=minute, second=0, microsecond=0)
    return format_utc(floored)


def bucket_end_for(bucket_start: str) -> str:
    return format_utc(parse_ts(bucket_start) + timedelta(minutes=5))


def bucket_sql(expr: str = "ts_utc") -> str:
    return (
        f"substr({expr},1,14) || printf('%02d', "
        f"(CAST(substr({expr},15,2) AS INTEGER) / 5) * 5) || ':00.000000Z'"
    )


def normalize_event(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("event must be a JSON object")
    event_id = raw.get("event_id")
    if not isinstance(event_id, str) or not event_id.strip():
        raise ValueError("event_id must be a non-empty string")
    gateway = raw.get("gateway")
    if not isinstance(gateway, str) or not gateway.strip():
        raise ValueError("gateway must be a non-empty string")
    metric = raw.get("metric")
    if not isinstance(metric, str) or not metric.strip():
        raise ValueError("metric must be a non-empty string")
    value = raw.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("value must be a number")
    dt = parse_ts(raw.get("ts"))
    return {
        "event_id": event_id,
        "gateway": gateway,
        "ts": raw.get("ts"),
        "ts_utc": format_utc(dt),
        "metric": metric,
        "value": float(value),
        "bucket_start": bucket_start_for(dt),
    }


def recompute_buckets(conn, pairs) -> int:
    """Recompute aggregate rows for the given (bucket_start, metric) pairs."""
    recomputed = 0
    for bucket_start, metric in sorted(pairs):
        end = bucket_end_for(bucket_start)
        row = conn.execute(
            """
            SELECT COUNT(*) AS n, COALESCE(SUM(value), 0.0) AS s
            FROM raw_events
            WHERE metric = ? AND ts_utc >= ? AND ts_utc < ?
            """,
            (metric, bucket_start, end),
        ).fetchone()
        if row["n"]:
            conn.execute(
                """
                INSERT INTO aggregates(bucket_start, metric, event_count, value_sum)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(bucket_start, metric) DO UPDATE SET
                    event_count = excluded.event_count,
                    value_sum = excluded.value_sum
                """,
                (bucket_start, metric, int(row["n"]), float(row["s"])),
            )
        else:
            conn.execute(
                "DELETE FROM aggregates WHERE bucket_start = ? AND metric = ?",
                (bucket_start, metric),
            )
        recomputed += 1
    return recomputed
