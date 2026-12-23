#!/usr/bin/env python3
"""Replay a JSONL event file into tidepool and report idempotency results."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="var/snapshot/events.jsonl")
    parser.add_argument("--db", default="")
    parser.add_argument("--batch-id", default="replay-1")
    parser.add_argument("--repeat", type=int, default=1)
    args = parser.parse_args()

    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
    input_path = Path(args.input)
    if not input_path.is_absolute():
        candidate = ROOT / input_path
        if candidate.exists():
            input_path = candidate

    def cli(argv, timeout=120):
        return subprocess.run(
            [sys.executable, "-m", "tidepool"] + [str(a) for a in argv],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    with tempfile.TemporaryDirectory(prefix="tidepool_replay_") as td:
        tmp = Path(td)
        db = Path(args.db) if args.db else tmp / "replay.sqlite"
        if cli(["migrate", "--db", db]).returncode != 0:
            print("migrate failed", file=sys.stderr)
            return 1
        ingests = []
        for _ in range(max(1, args.repeat)):
            proc = cli(
                [
                    "ingest",
                    "--db",
                    db,
                    "--input",
                    input_path,
                    "--batch-id",
                    args.batch_id,
                ]
            )
            if proc.returncode != 0:
                print(proc.stderr, file=sys.stderr)
                return 1
            ingests.append(json.loads(proc.stdout))
        import sqlite3

        conn = sqlite3.connect(str(db))
        try:
            raw_count = conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
            agg_rows = conn.execute("SELECT COUNT(*) FROM aggregates").fetchone()[0]
        finally:
            conn.close()
        query = cli(
            [
                "query",
                "daily",
                "--db",
                db,
                "--from",
                "2025-03-01",
                "--to",
                "2025-03-10",
            ]
        )
        daily = json.loads(query.stdout) if query.returncode == 0 else {}
        summary = {
            "input": str(input_path),
            "repeat": len(ingests),
            "ingests": ingests,
            "statuses": [item.get("status") for item in ingests],
            "inserted_counts": [item.get("inserted") for item in ingests],
            "raw_events": int(raw_count),
            "aggregate_rows": int(agg_rows),
            "total_events": daily.get("total_events"),
            "days": len(daily.get("days", [])),
        }
        print(json.dumps(summary, sort_keys=True))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
