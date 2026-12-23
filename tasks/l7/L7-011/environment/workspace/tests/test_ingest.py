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


def write_events(path, events):
    path.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    return path


def test_ingest_utc_events_updates_raw_and_aggregates(tmp_path):
    db = tmp_path / "tidepool.sqlite"
    events = [
        {
            "event_id": "u1",
            "gateway": "gw-01",
            "ts": "2025-03-01T00:02:00Z",
            "metric": "temp",
            "value": 2.0,
        },
        {
            "event_id": "u2",
            "gateway": "gw-01",
            "ts": "2025-03-01T00:07:00Z",
            "metric": "temp",
            "value": 3.0,
        },
    ]
    input_path = write_events(tmp_path / "events.jsonl", events)
    assert run_cli(["migrate", "--db", db]).returncode == 0
    result = run_cli(["ingest", "--db", db, "--input", input_path, "--batch-id", "b1"])
    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)
    assert summary["inserted"] == 2
    assert summary["batch_id"] == "b1"

    conn = sqlite3.connect(str(db))
    try:
        raw_count = conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
        agg_rows = conn.execute(
            "SELECT bucket_start, metric, event_count, value_sum FROM aggregates ORDER BY bucket_start"
        ).fetchall()
    finally:
        conn.close()
    assert raw_count == 2
    assert agg_rows == [
        ("2025-03-01T00:00:00.000000Z", "temp", 1, 2.0),
        ("2025-03-01T00:05:00.000000Z", "temp", 1, 3.0),
    ]

    buckets = json.loads(
        run_cli(
            [
                "query",
                "buckets",
                "--db",
                db,
                "--from",
                "2025-03-01T00:00:00Z",
                "--to",
                "2025-03-01T00:15:00Z",
                "--json",
            ]
        ).stdout
    )
    assert len(buckets["buckets"]) == 2
    for item in buckets["buckets"]:
        assert set(item) == {"bucket_start", "metric", "event_count", "value_sum"}
    assert buckets["total_events"] == 2
    assert buckets["total_value"] == 5.0

    daily = json.loads(
        run_cli(
            [
                "query",
                "daily",
                "--db",
                db,
                "--from",
                "2025-03-01",
                "--to",
                "2025-03-02",
                "--json",
            ]
        ).stdout
    )
    assert daily["days"] == [{"day": "2025-03-01", "event_count": 2, "value_sum": 5.0}]
    assert daily["total_events"] == 2


def test_ingest_rejects_invalid_json(tmp_path):
    db = tmp_path / "tidepool.sqlite"
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"event_id": "x"}\n', encoding="utf-8")
    assert run_cli(["migrate", "--db", db]).returncode == 0
    proc = run_cli(["ingest", "--db", db, "--input", bad, "--batch-id", "bad"])
    assert proc.returncode != 0
