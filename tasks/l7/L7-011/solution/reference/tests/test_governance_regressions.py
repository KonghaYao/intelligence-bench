import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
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
        "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n",
        encoding="utf-8",
    )
    return path


def parse_utc(text):
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text).astimezone(timezone.utc)


def fmt_utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def bucket_of(dt):
    utc = dt.astimezone(timezone.utc)
    return fmt_utc(utc.replace(minute=(utc.minute // 5) * 5, second=0, microsecond=0))


def expected_from_raw(raw_rows):
    buckets = {}
    days = {}
    for ts, metric, value in raw_rows:
        dt = parse_utc(ts)
        bucket = (bucket_of(dt), metric)
        slot = buckets.setdefault(bucket, [0, 0.0])
        slot[0] += 1
        slot[1] += float(value)
        day = dt.date().isoformat()
        dslot = days.setdefault(day, [0, 0.0])
        dslot[0] += 1
        dslot[1] += float(value)
    return buckets, days


def raw_rows(db):
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute("SELECT ts, metric, value FROM raw_events").fetchall()
    finally:
        conn.close()


def test_reimport_same_batch_is_idempotent(tmp_path):
    db = tmp_path / "tidepool.sqlite"
    events = [
        {"event_id": "i1", "gateway": "gw-01", "ts": "2025-03-01T00:02:00Z", "metric": "temp", "value": 2.0},
        {"event_id": "i2", "gateway": "gw-01", "ts": "2025-03-01T00:07:00Z", "metric": "temp", "value": 3.0},
        {"event_id": "i3", "gateway": "gw-02", "ts": "2025-03-01T08:12:00+08:00", "metric": "temp", "value": 4.0},
    ]
    input_path = write_events(tmp_path / "events.jsonl", events)
    assert run_cli(["migrate", "--db", db]).returncode == 0
    first = run_cli(["ingest", "--db", db, "--input", input_path, "--batch-id", "batch-1"])
    assert first.returncode == 0, first.stderr
    daily_first = json.loads(
        run_cli(["query", "daily", "--db", db, "--from", "2025-03-01", "--to", "2025-03-02"]).stdout
    )
    conn = sqlite3.connect(str(db))
    try:
        raw_first = conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
        agg_first = conn.execute("SELECT COUNT(*), SUM(event_count), SUM(value_sum) FROM aggregates").fetchone()
    finally:
        conn.close()
    second = run_cli(["ingest", "--db", db, "--input", input_path, "--batch-id", "batch-1"])
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout)["status"] == "duplicate"
    conn = sqlite3.connect(str(db))
    try:
        raw_second = conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
        agg_second = conn.execute("SELECT COUNT(*), SUM(event_count), SUM(value_sum) FROM aggregates").fetchone()
    finally:
        conn.close()
    daily_second = json.loads(
        run_cli(["query", "daily", "--db", db, "--from", "2025-03-01", "--to", "2025-03-02"]).stdout
    )
    assert (raw_first, agg_first, daily_first) == (raw_second, agg_second, daily_second)


def test_failed_import_is_atomic_and_retry_succeeds(tmp_path):
    db = tmp_path / "tidepool.sqlite"
    bad = tmp_path / "bad.jsonl"
    bad.write_text(
        json.dumps({"event_id": "a1", "gateway": "gw-01", "ts": "2025-03-01T00:02:00Z", "metric": "temp", "value": 1.0})
        + "\n{not-json}\n",
        encoding="utf-8",
    )
    assert run_cli(["migrate", "--db", db]).returncode == 0
    failed = run_cli(["ingest", "--db", db, "--input", bad, "--batch-id", "atomic-1"])
    assert failed.returncode != 0
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM aggregates").fetchone()[0] == 0
    finally:
        conn.close()
    good = write_events(
        tmp_path / "good.jsonl",
        [
            {"event_id": "a1", "gateway": "gw-01", "ts": "2025-03-01T00:02:00Z", "metric": "temp", "value": 1.0}
        ],
    )
    retry = run_cli(["ingest", "--db", db, "--input", good, "--batch-id", "atomic-2"])
    assert retry.returncode == 0, retry.stderr
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM aggregates").fetchone()[0] == 1
    finally:
        conn.close()


def test_late_event_recomputes_bucket_and_daily(tmp_path):
    db = tmp_path / "tidepool.sqlite"
    assert run_cli(["migrate", "--db", db]).returncode == 0
    early = write_events(
        tmp_path / "early.jsonl",
        [
            {"event_id": "l1", "gateway": "gw-01", "ts": "2025-03-01T00:02:00Z", "metric": "temp", "value": 2.0},
            {"event_id": "l2", "gateway": "gw-01", "ts": "2025-03-02T05:10:00Z", "metric": "temp", "value": 5.0},
        ],
    )
    assert run_cli(["ingest", "--db", db, "--input", early, "--batch-id", "b1"]).returncode == 0
    late = write_events(
        tmp_path / "late.jsonl",
        [
            {"event_id": "l3", "gateway": "gw-01", "ts": "2025-03-01T00:03:00Z", "metric": "temp", "value": 4.0}
        ],
    )
    assert run_cli(["ingest", "--db", db, "--input", late, "--batch-id", "b2"]).returncode == 0

    buckets, days = expected_from_raw(raw_rows(db))
    queried_buckets = json.loads(
        run_cli(
            [
                "query",
                "buckets",
                "--db",
                db,
                "--from",
                "2025-03-01T00:00:00Z",
                "--to",
                "2025-03-01T00:05:00Z",
            ]
        ).stdout
    )["buckets"]
    assert queried_buckets == [
        {
            "bucket_start": "2025-03-01T00:00:00.000000Z",
            "metric": "temp",
            "event_count": buckets[("2025-03-01T00:00:00.000000Z", "temp")][0],
            "value_sum": buckets[("2025-03-01T00:00:00.000000Z", "temp")][1],
        }
    ]
    assert queried_buckets[0]["event_count"] == 2
    assert queried_buckets[0]["value_sum"] == 6.0
    queried_days = json.loads(
        run_cli(["query", "daily", "--db", db, "--from", "2025-03-01", "--to", "2025-03-03"]).stdout
    )
    assert queried_days["days"][0]["event_count"] == 2
    assert queried_days["days"][0]["value_sum"] == 6.0


def test_timezone_offsets_normalize_to_utc(tmp_path):
    db = tmp_path / "tidepool.sqlite"
    assert run_cli(["migrate", "--db", db]).returncode == 0
    events = write_events(
        tmp_path / "tz.jsonl",
        [
            {
                "event_id": "tz1",
                "gateway": "gw-01",
                "ts": "2025-03-01T23:30:00-05:00",
                "metric": "temp",
                "value": 7.0,
            }
        ],
    )
    assert run_cli(["ingest", "--db", db, "--input", events, "--batch-id", "tz-b"]).returncode == 0
    conn = sqlite3.connect(str(db))
    try:
        ts_utc = conn.execute("SELECT ts_utc FROM raw_events").fetchone()[0]
    finally:
        conn.close()
    assert ts_utc == "2025-03-02T04:30:00.000000Z"
    daily = json.loads(
        run_cli(["query", "daily", "--db", db, "--from", "2025-03-01", "--to", "2025-03-03"]).stdout
    )
    assert daily["days"] == [
        {"day": "2025-03-02", "event_count": 1, "value_sum": 7.0}
    ]
    buckets = json.loads(
        run_cli(
            [
                "query",
                "buckets",
                "--db",
                db,
                "--from",
                "2025-03-02T04:30:00Z",
                "--to",
                "2025-03-02T04:35:00Z",
            ]
        ).stdout
    )
    assert buckets["buckets"] == [
        {
            "bucket_start": "2025-03-02T04:30:00.000000Z",
            "metric": "temp",
            "event_count": 1,
            "value_sum": 7.0,
        }
    ]


def test_retention_recomputes_partial_bucket_and_check_detects_mismatch(tmp_path):
    db = tmp_path / "tidepool.sqlite"
    assert run_cli(["migrate", "--db", db]).returncode == 0
    events = write_events(
        tmp_path / "events.jsonl",
        [
            {"event_id": "c1", "gateway": "gw-01", "ts": "2025-03-01T00:03:00Z", "metric": "temp", "value": 2.0},
            {"event_id": "c2", "gateway": "gw-01", "ts": "2025-03-01T00:04:30Z", "metric": "temp", "value": 3.0},
            {"event_id": "c3", "gateway": "gw-01", "ts": "2025-03-01T00:06:00Z", "metric": "temp", "value": 5.0},
        ],
    )
    assert run_cli(["ingest", "--db", db, "--input", events, "--batch-id", "c-b"]).returncode == 0
    cleaned = run_cli(["cleanup", "--db", db, "--before", "2025-03-01T00:04:00Z"])
    assert cleaned.returncode == 0, cleaned.stderr
    conn = sqlite3.connect(str(db))
    try:
        ids = [row[0] for row in conn.execute("SELECT event_id FROM raw_events ORDER BY event_id")]
        agg = conn.execute(
            "SELECT bucket_start, metric, event_count, value_sum FROM aggregates ORDER BY bucket_start, metric"
        ).fetchall()
    finally:
        conn.close()
    assert ids == ["c2", "c3"]
    assert agg == [
        ("2025-03-01T00:00:00.000000Z", "temp", 1, 3.0),
        ("2025-03-01T00:05:00.000000Z", "temp", 1, 5.0),
    ]
    assert run_cli(["check", "--db", db]).returncode == 0

    conn = sqlite3.connect(str(db))
    try:
        conn.execute("UPDATE aggregates SET event_count = event_count + 1")
        conn.commit()
    finally:
        conn.close()
    assert run_cli(["check", "--db", db]).returncode != 0


def test_migration_can_run_twice_on_copy(tmp_path):
    db = tmp_path / "tidepool.sqlite"
    assert run_cli(["migrate", "--db", db]).returncode == 0
    events = write_events(
        tmp_path / "events.jsonl",
        [{"event_id": "m1", "gateway": "gw-01", "ts": "2025-03-01T01:02:00Z", "metric": "temp", "value": 1.5}],
    )
    assert run_cli(["ingest", "--db", db, "--input", events, "--batch-id", "mb"]).returncode == 0
    copy_db = tmp_path / "copy.sqlite"
    copy_db.write_bytes(db.read_bytes())
    assert run_cli(["migrate", "--db", copy_db]).returncode == 0
    first_dump = dump_db(copy_db)
    assert run_cli(["migrate", "--db", copy_db]).returncode == 0
    assert dump_db(copy_db) == first_dump


def dump_db(path):
    conn = sqlite3.connect(str(path))
    try:
        schema = conn.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        data = {}
        for table in tables:
            data[table] = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
        return schema, data
    finally:
        conn.close()
