import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")


def run_cli(args, timeout=10):
    return subprocess.run(
        [sys.executable, "-m", "relayd"] + [str(a) for a in args],
        cwd=str(ROOT),
        env=ENV,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def write_job(path, spec):
    path.write_text(json.dumps(spec), encoding="utf-8")
    return path


def db_counts(db):
    conn = sqlite3.connect(str(db), timeout=10)
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        return {
            row[0]: row[1]
            for row in conn.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status")
        }
    finally:
        conn.close()


def test_permanent_failure_dead_letters_and_stops_retrying(tmp_path):
    db = tmp_path / "queue.sqlite"
    job = write_job(
        tmp_path / "perm.json",
        {
            "id": "perm-1",
            "command": [sys.executable, "-c", "import sys; sys.exit(2)"],
            "max_attempts": 3,
        },
    )
    assert run_cli(["init", "--db", db]).returncode == 0
    assert run_cli(["submit", "--db", db, "--job", job]).returncode == 0
    result = run_cli(
        ["run", "--db", db, "--workers", "1", "--log-dir", tmp_path / "logs"],
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    shown = json.loads(run_cli(["show", "--db", db, "--id", "perm-1"]).stdout)
    assert shown["status"] == "failed"
    assert shown["dead_letter"] is True
    assert 1 <= shown["attempts"] <= 3
    first_attempts = shown["attempts"]

    assert run_cli(
        ["run", "--db", db, "--workers", "1", "--log-dir", tmp_path / "logs"],
        timeout=5,
    ).returncode == 0
    again = json.loads(run_cli(["show", "--db", db, "--id", "perm-1"]).stdout)
    assert again["attempts"] == first_attempts


def test_transient_failure_retries_then_recovers(tmp_path):
    db = tmp_path / "queue.sqlite"
    counter = tmp_path / "counter.txt"
    marker = tmp_path / "transient.marker"
    script = (
        "import pathlib, sys; "
        f"p = pathlib.Path({str(counter)!r}); "
        "n = int(p.read_text()) if p.exists() else 0; "
        "p.write_text(str(n + 1)); "
        "sys.exit(1 if n < 2 else 0)"
    )
    job = write_job(
        tmp_path / "transient.json",
        {
            "id": "transient-1",
            "command": [sys.executable, "-c", script],
            "max_attempts": 4,
            "side_effect": str(marker),
        },
    )
    assert run_cli(["init", "--db", db]).returncode == 0
    assert run_cli(["submit", "--db", db, "--job", job]).returncode == 0
    result = run_cli(
        [
            "run",
            "--db",
            db,
            "--workers",
            "1",
            "--log-dir",
            tmp_path / "logs",
            "--retry-base",
            "0.01",
            "--retry-max",
            "0.02",
        ],
        timeout=8,
    )
    assert result.returncode == 0, result.stderr
    shown = json.loads(run_cli(["show", "--db", db, "--id", "transient-1"]).stdout)
    assert shown["status"] == "done"
    assert shown["attempts"] == 3
    assert marker.read_text(encoding="utf-8").splitlines() == ["transient-1"]


def test_expired_lease_is_recovered_without_duplicate_effect(tmp_path):
    db = tmp_path / "queue.sqlite"
    marker = tmp_path / "lease.marker"
    assert run_cli(["init", "--db", db]).returncode == 0
    now = time.time()
    conn = sqlite3.connect(str(db), timeout=10)
    try:
        conn.execute(
            """
            INSERT INTO jobs (
                id, command, timeout_sec, max_attempts, status, attempts,
                side_effect, created_at, updated_at, started_at, lease_owner,
                lease_expires_at, dead_letter
            ) VALUES (?, ?, 10, 3, 'running', 1, ?, ?, ?, ?, 'dead-worker', ?, 0)
            """,
            (
                "lease-job",
                json.dumps([sys.executable, "-c", "pass"]),
                str(marker),
                now - 60,
                now - 20,
                now - 20,
                now - 10,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    marker.write_text("lease-job\n", encoding="utf-8")

    result = run_cli(
        ["run", "--db", db, "--workers", "1", "--log-dir", tmp_path / "logs"],
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    shown = json.loads(run_cli(["show", "--db", db, "--id", "lease-job"]).stdout)
    assert shown["status"] == "done"
    assert shown["lease_owner"] is None
    assert marker.read_text(encoding="utf-8").splitlines() == ["lease-job"]


def test_worker_drains_and_exits_on_sigterm(tmp_path):
    db = tmp_path / "queue.sqlite"
    assert run_cli(["init", "--db", db]).returncode == 0
    batch = tmp_path / "batch.jsonl"
    lines = []
    for index in range(16):
        lines.append(
            json.dumps(
                {
                    "id": f"drain-{index}",
                    "command": ["/bin/sh", "-c", "sleep 0.1"],
                    "side_effect": str(tmp_path / f"drain-{index}.marker"),
                    "timeout_sec": 5,
                }
            )
        )
    batch.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert run_cli(["submit", "--db", db, "--batch", batch]).returncode == 0

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "relayd",
            "worker",
            "--db",
            str(db),
            "--workers",
            "4",
            "--log-dir",
            str(tmp_path / "logs"),
            "--lease-seconds",
            "5",
            "--drain-timeout",
            "5",
        ],
        cwd=str(ROOT),
        env=ENV,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.time() + 3
        started = False
        while time.time() < deadline:
            counts = db_counts(db)
            if counts.get("running", 0) > 0:
                started = True
                break
            time.sleep(0.03)
        assert started, "worker did not claim any job"
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait(timeout=5)

    status = json.loads(run_cli(["status", "--db", db, "--json"]).stdout)
    assert status["running"] == 0
    assert status["total"] == 16
    check = run_cli(["check", "--db", db])
    assert check.returncode == 0, check.stdout + check.stderr


def test_failure_log_growth_is_bounded(tmp_path):
    db = tmp_path / "queue.sqlite"
    logs = tmp_path / "logs"
    batch = tmp_path / "batch.jsonl"
    lines = []
    for index in range(24):
        lines.append(
            json.dumps(
                {
                    "id": f"fail-{index}",
                    "command": ["/bin/sh", "-c", "printf '%15000s' x >&2; exit 2"],
                    "max_attempts": 2,
                }
            )
        )
    batch.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert run_cli(["init", "--db", db]).returncode == 0
    assert run_cli(["submit", "--db", db, "--batch", batch]).returncode == 0
    result = run_cli(
        [
            "run",
            "--db",
            db,
            "--workers",
            "4",
            "--log-dir",
            logs,
            "--retry-base",
            "0.001",
            "--retry-max",
            "0.002",
        ],
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    status = json.loads(run_cli(["status", "--db", db, "--json"]).stdout)
    assert status["failed"] == 24
    assert status["dead_letter"] == 24
    assert status["queued"] == 0
    log_bytes = sum(p.stat().st_size for p in logs.rglob("*") if p.is_file())
    assert log_bytes < 4 * 1024 * 1024
