"""JSONL event ingestion."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from .aggregate import bucket_start_for, normalize_event
from .db import connect


def _timestamp_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def import_batch(db_path: str | Path, input_path: str | Path, batch_id: str) -> dict:
    if not isinstance(batch_id, str) or not batch_id.strip():
        raise ValueError("batch_id must be a non-empty string")
    conn = connect(db_path)
    inserted = 0
    try:
        with Path(input_path).open(encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                raw = json.loads(line)
                event = normalize_event(raw)
                conn.execute(
                    """
                    INSERT INTO raw_events(
                        event_id, gateway, ts, ts_utc, metric, value, batch_id, ingested_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event["event_id"],
                        event["gateway"],
                        event["ts"],
                        event["ts_utc"],
                        event["metric"],
                        event["value"],
                        batch_id,
                        _timestamp_now(),
                    ),
                )
                inserted += 1
                state = conn.execute(
                    "SELECT value FROM ingest_state WHERE key = 'watermark'"
                ).fetchone()
                watermark = state["value"] if state else None
                bucket = event["bucket_start"]
                if watermark is None or bucket >= watermark:
                    row = conn.execute(
                        "SELECT event_count, value_sum FROM aggregates WHERE bucket_start = ? AND metric = ?",
                        (bucket, event["metric"]),
                    ).fetchone()
                    if row is None:
                        conn.execute(
                            "INSERT INTO aggregates(bucket_start, metric, event_count, value_sum) VALUES (?, ?, 1, ?)",
                            (bucket, event["metric"], event["value"]),
                        )
                    else:
                        conn.execute(
                            "UPDATE aggregates SET event_count = event_count + 1, value_sum = value_sum + ? WHERE bucket_start = ? AND metric = ?",
                            (event["value"], bucket, event["metric"]),
                        )
                    if watermark is None or bucket > watermark:
                        conn.execute(
                            "INSERT INTO ingest_state(key, value) VALUES ('watermark', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (bucket,),
                        )
    finally:
        conn.close()
    return {
        "batch_id": batch_id,
        "status": "accepted",
        "inserted": inserted,
        "skipped": 0,
    }
