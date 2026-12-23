import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from relayd.store import (  # noqa: E402
    JobExistsError,
    connect,
    enqueue_job,
    get_job,
    init_db,
    status_counts,
)


def test_enqueue_and_get_job_roundtrip(tmp_path):
    conn = connect(tmp_path / "queue.sqlite")
    init_db(conn)
    job = enqueue_job(
        conn,
        {
            "id": "job-1",
            "command": ["/bin/echo", "hello"],
            "max_attempts": 4,
            "timeout_sec": 12,
            "side_effect": str(tmp_path / "marker"),
        },
    )
    assert job["id"] == "job-1"
    assert job["status"] == "queued"
    assert job["attempts"] == 0
    assert job["max_attempts"] == 4
    assert job["timeout_sec"] == 12.0
    assert job["command"] == ["/bin/echo", "hello"]
    assert job["side_effect"] == str(tmp_path / "marker")
    assert job["dead_letter"] is False

    fetched = get_job(conn, "job-1")
    assert fetched is not None
    assert fetched["command"] == ["/bin/echo", "hello"]
    counts = status_counts(conn)
    assert counts == {
        "queued": 1,
        "running": 0,
        "done": 0,
        "failed": 0,
        "dead_letter": 0,
        "total": 1,
    }
    conn.close()


def test_enqueue_duplicate_id_rejected(tmp_path):
    conn = connect(tmp_path / "queue.sqlite")
    init_db(conn)
    spec = {"id": "dup", "command": ["/bin/true"]}
    enqueue_job(conn, spec)
    with pytest.raises(JobExistsError):
        enqueue_job(conn, spec)
    conn.close()


def test_invalid_job_spec_rejected(tmp_path):
    conn = connect(tmp_path / "queue.sqlite")
    init_db(conn)
    with pytest.raises(ValueError):
        enqueue_job(conn, {"id": "bad", "command": []})
    with pytest.raises(ValueError):
        enqueue_job(conn, {"command": ["/bin/true"]})
    conn.close()
