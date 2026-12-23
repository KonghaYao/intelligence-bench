"""Idempotent, atomic JSONL event ingestion."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from .aggregate import normalize_event, recompute_buckets
from .db import connect


class BatchConflictError(ValueError):
    pass


def _timestamp_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def import_batch(db_path: str | Path, input_path: str | Path, batch_id: str) -> dict:
    if not isinstance(batch_id, str) or not batch_id.strip():
        raise ValueError("batch_id must be a non-empty string")
    payload = Path(input_path).read_bytes()
    fingerprint = hashlib.sha256(payload).hexdigest()
    events = []
    for line in payload.decode("utf-8").splitlines():
        if not line.strip():
            continue
        events.append(normalize_event(json.loads(line)))

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT fingerprint, event_count FROM batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if existing is not None:
                if existing["fingerprint"] != fingerprint:
                    conn.execute("ROLLBACK")
                    raise BatchConflictError(
                        f"batch {batch_id} already exists with different content"
                    )
                conn.execute("ROLLBACK")
                return {
                    "batch_id": batch_id,
                    "status": "duplicate",
                    "inserted": 0,
                    "skipped": len(events),
                    "fingerprint": fingerprint,
                }
            ingested_at = _timestamp_now()
            before_total = conn.total_changes
            conn.executemany(
                """
                INSERT OR IGNORE INTO raw_events(
                    event_id, gateway, ts, ts_utc, metric, value, batch_id, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        event["event_id"],
                        event["gateway"],
                        event["ts"],
                        event["ts_utc"],
                        event["metric"],
                        event["value"],
                        batch_id,
                        ingested_at,
                    )
                    for event in events
                ],
            )
            inserted = int(conn.total_changes - before_total)
            affected = {(event["bucket_start"], event["metric"]) for event in events}
            if affected:
                recompute_buckets(conn, affected)
            conn.execute(
                "INSERT INTO batches(batch_id, fingerprint, event_count, accepted_at) VALUES (?, ?, ?, ?)",
                (batch_id, fingerprint, len(events), ingested_at),
            )
            max_ts = conn.execute("SELECT MAX(ts_utc) AS m FROM raw_events").fetchone()["m"]
            if max_ts:
                conn.execute(
                    "INSERT INTO ingest_state(key, value) VALUES ('watermark', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (max_ts,),
                )
            conn.execute("COMMIT")
        except BatchConflictError:
            raise
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return {
        "batch_id": batch_id,
        "status": "accepted",
        "inserted": inserted,
        "skipped": len(events) - inserted,
        "fingerprint": fingerprint,
    }
