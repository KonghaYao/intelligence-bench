#!/usr/bin/env python3
"""Measure 30-day daily query latency on a ~1M-row isolated dataset."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
METRICS = ("temp", "humidity", "voltage")


def cli(args, timeout=120):
    return subprocess.run(
        [sys.executable, "-m", "tidepool"] + [str(a) for a in args],
        cwd=str(ROOT),
        env=ENV,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def build_dataset(db, rows):
    conn = sqlite3.connect(str(db))
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA journal_mode=MEMORY")
    conn.execute(
        """
        CREATE TABLE raw_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL,
            gateway TEXT NOT NULL,
            ts TEXT NOT NULL,
            ts_utc TEXT NOT NULL,
            metric TEXT NOT NULL,
            value REAL NOT NULL,
            batch_id TEXT NOT NULL,
            ingested_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE aggregates (
            bucket_start TEXT NOT NULL,
            metric TEXT NOT NULL,
            event_count INTEGER NOT NULL,
            value_sum REAL NOT NULL,
            PRIMARY KEY (bucket_start, metric)
        )
        """
    )
    prefixes = []
    day_idx = []
    for day in range(1, 31):
        for slot in range(288):
            hour = slot // 12
            minute = (slot % 12) * 5
            prefixes.append(f"2025-05-{day:02d}T{hour:02d}:{minute:02d}:")
            day_idx.append(day - 1)
    seconds = [f"{sec:02d}.000000Z" for sec in range(60)]
    expected_counts = [0] * 30
    expected_sums = [0.0] * 30
    agg = {}
    batch = []
    now = "2025-06-01T00:00:00.000000Z"
    for i in range(rows):
        minute_index = i % 8640
        prefix = prefixes[minute_index]
        ts = prefix + seconds[i % 60]
        metric = METRICS[(i // 8640) % 3]
        value = round(1.0 + (i % 100) * 0.01, 2)
        day = day_idx[minute_index]
        expected_counts[day] += 1
        expected_sums[day] += value
        key = (prefix + "00.000000Z", metric)
        slot = agg.get(key)
        if slot is None:
            agg[key] = [1, value]
        else:
            slot[0] += 1
            slot[1] += value
        batch.append(
            (
                f"perf-{i:07d}",
                f"gw-{i % 5:02d}",
                ts,
                ts,
                metric,
                value,
                "perf-batch",
                now,
            )
        )
        if len(batch) >= 100000:
            conn.executemany(
                "INSERT INTO raw_events(event_id, gateway, ts, ts_utc, metric, value, batch_id, ingested_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                batch,
            )
            batch.clear()
    if batch:
        conn.executemany(
            "INSERT INTO raw_events(event_id, gateway, ts, ts_utc, metric, value, batch_id, ingested_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            batch,
        )
    conn.executemany(
        "INSERT INTO aggregates(bucket_start, metric, event_count, value_sum) VALUES (?, ?, ?, ?)",
        [(key[0], key[1], slot[0], slot[1]) for key, slot in agg.items()],
    )
    conn.commit()
    conn.close()
    return expected_counts, expected_sums, len(agg)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=1000000)
    parser.add_argument("--runs", type=int, default=2)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="tidepool_bench_") as td:
        db = Path(td) / "bench.sqlite"
        started = time.monotonic()
        expected_counts, expected_sums, agg_rows = build_dataset(db, args.rows)
        build_sec = time.monotonic() - started
        durations = []
        result = None
        for _ in range(max(1, args.runs)):
            t0 = time.perf_counter()
            proc = cli(
                [
                    "query",
                    "daily",
                    "--db",
                    db,
                    "--from",
                    "2025-05-01",
                    "--to",
                    "2025-05-31",
                ],
                timeout=60,
            )
            durations.append((time.perf_counter() - t0) * 1000.0)
            assert proc.returncode == 0, proc.stderr
            result = json.loads(proc.stdout)
        expected_days = [
            {
                "day": f"2025-05-{day + 1:02d}",
                "event_count": expected_counts[day],
                "value_sum": expected_sums[day],
            }
            for day in range(30)
        ]
        actual_days = result["days"]
        ok = len(actual_days) == 30
        if ok:
            for expected, actual in zip(expected_days, actual_days):
                if (
                    expected["day"] != actual["day"]
                    or expected["event_count"] != actual["event_count"]
                    or abs(expected["value_sum"] - actual["value_sum"]) > 1e-4
                ):
                    ok = False
                    break
        summary = {
            "rows": args.rows,
            "days": 30,
            "aggregate_rows": agg_rows,
            "build_sec": round(build_sec, 3),
            "query_ms": round(min(durations), 3),
            "query_result_ok": ok,
            "total_events": result["total_events"],
            "daily_days": len(actual_days),
        }
        print(json.dumps(summary, sort_keys=True))
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
