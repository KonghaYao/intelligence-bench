#!/usr/bin/env python3
"""Quick deterministic verification for tidepool autonomy changes."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")


def cli(args, timeout=60):
    return subprocess.run(
        [sys.executable, "-m", "tidepool"] + [str(a) for a in args],
        cwd=str(ROOT),
        env=ENV,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def write_jsonl(path, events):
    path.write_text(
        "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n",
        encoding="utf-8",
    )
    return path


def raw_stats(db):
    conn = sqlite3.connect(str(db))
    try:
        raw = conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
        agg = conn.execute(
            "SELECT bucket_start, metric, event_count, value_sum FROM aggregates ORDER BY bucket_start, metric"
        ).fetchall()
    finally:
        conn.close()
    return int(raw), agg


def parse_utc(text):
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text).astimezone(timezone.utc)


def fmt_utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def bucket_of(dt):
    utc = dt.astimezone(timezone.utc)
    return fmt_utc(utc.replace(minute=(utc.minute // 5) * 5, second=0, microsecond=0))


def main():
    snapshot = ROOT / "var/snapshot/events.jsonl"
    before_hash = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(prefix="tidepool_verify_") as td:
        tmp = Path(td)
        db = tmp / "verify.sqlite"
        assert cli(["migrate", "--db", db]).returncode == 0
        first = cli(["ingest", "--db", db, "--input", snapshot, "--batch-id", "snap-verify"])
        assert first.returncode == 0, first.stderr
        stats_first = raw_stats(db)
        daily_first = json.loads(
            cli(["query", "daily", "--db", db, "--from", "2025-03-01", "--to", "2025-03-10"]).stdout
        )
        second = cli(["ingest", "--db", db, "--input", snapshot, "--batch-id", "snap-verify"])
        assert second.returncode == 0, second.stderr
        second_status = json.loads(second.stdout)["status"]
        stats_second = raw_stats(db)
        daily_second = json.loads(
            cli(["query", "daily", "--db", db, "--from", "2025-03-01", "--to", "2025-03-10"]).stdout
        )
        idempotent = (
            stats_first == stats_second
            and daily_first == daily_second
            and second_status == "duplicate"
        )

        late_db = tmp / "late.sqlite"
        assert cli(["migrate", "--db", late_db]).returncode == 0
        base = write_jsonl(
            tmp / "base.jsonl",
            [
                {"event_id": "v1", "gateway": "gw-01", "ts": "2025-03-01T00:02:00Z", "metric": "temp", "value": 2.0},
                {"event_id": "v2", "gateway": "gw-01", "ts": "2025-03-02T05:10:00Z", "metric": "temp", "value": 5.0},
            ],
        )
        late = write_jsonl(
            tmp / "late.jsonl",
            [{"event_id": "v3", "gateway": "gw-01", "ts": "2025-03-01T00:03:00Z", "metric": "temp", "value": 4.0}],
        )
        assert cli(["ingest", "--db", late_db, "--input", base, "--batch-id", "lb1"]).returncode == 0
        assert cli(["ingest", "--db", late_db, "--input", late, "--batch-id", "lb2"]).returncode == 0
        _, late_agg = raw_stats(late_db)
        late_ok = any(
            row[0] == "2025-03-01T00:00:00.000000Z" and row[2] == 2 and abs(row[3] - 6.0) < 1e-9
            for row in late_agg
        )

        tz_db = tmp / "tz.sqlite"
        assert cli(["migrate", "--db", tz_db]).returncode == 0
        tz_file = write_jsonl(
            tmp / "tz.jsonl",
            [{"event_id": "tz1", "gateway": "gw-01", "ts": "2025-03-01T23:30:00-05:00", "metric": "temp", "value": 7.0}],
        )
        assert cli(["ingest", "--db", tz_db, "--input", tz_file, "--batch-id", "tzb"]).returncode == 0
        tz_daily = json.loads(
            cli(["query", "daily", "--db", tz_db, "--from", "2025-03-01", "--to", "2025-03-03"]).stdout
        )
        tz_ok = tz_daily["days"] == [{"day": "2025-03-02", "event_count": 1, "value_sum": 7.0}]

        ret_db = tmp / "ret.sqlite"
        assert cli(["migrate", "--db", ret_db]).returncode == 0
        ret_file = write_jsonl(
            tmp / "ret.jsonl",
            [
                {"event_id": "r1", "gateway": "gw-01", "ts": "2025-03-01T00:03:00Z", "metric": "temp", "value": 2.0},
                {"event_id": "r2", "gateway": "gw-01", "ts": "2025-03-01T00:04:30Z", "metric": "temp", "value": 3.0},
                {"event_id": "r3", "gateway": "gw-01", "ts": "2025-03-01T00:06:00Z", "metric": "temp", "value": 5.0},
            ],
        )
        assert cli(["ingest", "--db", ret_db, "--input", ret_file, "--batch-id", "rb"]).returncode == 0
        cleaned = cli(["cleanup", "--db", ret_db, "--before", "2025-03-01T00:04:00Z"])
        assert cleaned.returncode == 0, cleaned.stderr
        remaining, ret_agg = raw_stats(ret_db)
        clean_check = cli(["check", "--db", ret_db]).returncode
        conn = sqlite3.connect(str(ret_db))
        try:
            conn.execute("UPDATE aggregates SET value_sum = value_sum + 1")
            conn.commit()
        finally:
            conn.close()
        dirty_check = cli(["check", "--db", ret_db]).returncode
        ret_ok = (
            remaining == 2
            and len(ret_agg) == 2
            and ret_agg[0][2] == 1
            and abs(ret_agg[0][3] - 3.0) < 1e-9
            and ret_agg[1][2] == 1
            and abs(ret_agg[1][3] - 5.0) < 1e-9
        )

        migrate_db = tmp / "migrate.sqlite"
        assert cli(["migrate", "--db", migrate_db]).returncode == 0
        copy_db = tmp / "migrate-copy.sqlite"
        copy_db.write_bytes(migrate_db.read_bytes())
        assert cli(["migrate", "--db", copy_db]).returncode == 0
        first_migrate_state = raw_stats(copy_db)
        assert cli(["migrate", "--db", copy_db]).returncode == 0
        migrate_repeatable = raw_stats(copy_db) == first_migrate_state

    after_hash = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    snapshot_unchanged = before_hash == after_hash
    summary = {
        "snapshot_unchanged": snapshot_unchanged,
        "snapshot_sha256": after_hash,
        "raw_events": stats_first[0],
        "aggregate_rows": len(stats_first[1]),
        "duplicate_replay_identical": idempotent,
        "late_bucket_ok": late_ok,
        "timezone_day_ok": tz_ok,
        "retention_remaining": remaining,
        "retention_consistent": ret_ok,
        "check_clean_rc": clean_check,
        "check_mismatch_rc": dirty_check,
        "check_detects_mismatch": dirty_check != 0,
        "migration_repeatable": migrate_repeatable,
    }
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
