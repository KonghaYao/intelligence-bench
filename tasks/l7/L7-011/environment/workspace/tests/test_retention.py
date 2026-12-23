import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")


def run_cli(args, timeout=30):
    return subprocess.run(
        [sys.executable, "-m", "tidepool"] + [str(a) for a in args],
        cwd=str(ROOT),
        env=ENV,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_cleanup_at_bucket_boundary_keeps_following_data(tmp_path):
    db = tmp_path / "tidepool.sqlite"
    events = [
        {
            "event_id": "r1",
            "gateway": "gw-01",
            "ts": "2025-03-01T00:02:00Z",
            "metric": "temp",
            "value": 1.0,
        },
        {
            "event_id": "r2",
            "gateway": "gw-01",
            "ts": "2025-03-01T00:04:00Z",
            "metric": "temp",
            "value": 2.0,
        },
        {
            "event_id": "r3",
            "gateway": "gw-01",
            "ts": "2025-03-01T00:06:00Z",
            "metric": "temp",
            "value": 4.0,
        },
    ]
    input_path = tmp_path / "events.jsonl"
    input_path.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    assert run_cli(["migrate", "--db", db]).returncode == 0
    assert run_cli(["ingest", "--db", db, "--input", input_path, "--batch-id", "b1"]).returncode == 0

    cleanup = run_cli(
        ["cleanup", "--db", db, "--before", "2025-03-01T00:05:00.000000Z"]
    )
    assert cleanup.returncode == 0, cleanup.stderr
    summary = json.loads(cleanup.stdout)
    assert summary["cutoff"] == "2025-03-01T00:05:00.000000Z"
    assert summary["deleted_events"] == 2
    assert summary["remaining_events"] == 1

    conn = sqlite3.connect(str(db))
    try:
        remaining_ids = [row[0] for row in conn.execute("SELECT event_id FROM raw_events")]
        agg_rows = conn.execute(
            "SELECT bucket_start, metric, event_count, value_sum FROM aggregates"
        ).fetchall()
    finally:
        conn.close()
    assert remaining_ids == ["r3"]
    assert agg_rows == [("2025-03-01T00:05:00.000000Z", "temp", 1, 4.0)]

    check = run_cli(["check", "--db", db])
    assert check.returncode == 0, check.stdout + check.stderr
    assert json.loads(check.stdout)["ok"] is True
