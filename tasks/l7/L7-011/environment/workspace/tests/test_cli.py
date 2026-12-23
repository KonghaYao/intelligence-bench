import hashlib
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


def test_migrate_is_repeatable_and_rebuild_matches(tmp_path):
    db = tmp_path / "tidepool.sqlite"
    first = run_cli(["migrate", "--db", db, "--json"])
    assert first.returncode == 0, first.stderr
    payload = json.loads(first.stdout)
    for key in ("db", "schema_version", "status"):
        assert key in payload

    events = [
        {
            "event_id": "m1",
            "gateway": "gw-01",
            "ts": "2025-03-01T01:03:00Z",
            "metric": "humidity",
            "value": 12.5,
        }
    ]
    input_path = tmp_path / "events.jsonl"
    input_path.write_text(json.dumps(events[0]) + "\n", encoding="utf-8")
    assert run_cli(["ingest", "--db", db, "--input", input_path, "--batch-id", "b1"]).returncode == 0

    second = run_cli(["migrate", "--db", db, "--json"])
    assert second.returncode == 0, second.stderr

    conn = sqlite3.connect(str(db))
    try:
        before = conn.execute(
            "SELECT bucket_start, metric, event_count, value_sum FROM aggregates ORDER BY bucket_start, metric"
        ).fetchall()
        conn.execute("DELETE FROM aggregates")
        conn.commit()
    finally:
        conn.close()
    rebuild = run_cli(["rebuild", "--db", db, "--json"])
    assert rebuild.returncode == 0, rebuild.stderr
    assert json.loads(rebuild.stdout)["aggregated_rows"] == 1
    conn = sqlite3.connect(str(db))
    try:
        after = conn.execute(
            "SELECT bucket_start, metric, event_count, value_sum FROM aggregates ORDER BY bucket_start, metric"
        ).fetchall()
    finally:
        conn.close()
    assert after == before


def test_snapshot_manifest_matches_events_file():
    snapshot_dir = ROOT / "var/snapshot"
    manifest = json.loads((snapshot_dir / "manifest.json").read_text(encoding="utf-8"))
    data = (snapshot_dir / "events.jsonl").read_bytes()
    assert hashlib.sha256(data).hexdigest() == manifest["sha256"]
    assert len(data.decode("utf-8").splitlines()) == manifest["lines"]
