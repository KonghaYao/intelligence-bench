import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")


def run_cli(args, timeout=20):
    return subprocess.run(
        [sys.executable, "-m", "relayd"] + [str(a) for a in args],
        cwd=str(ROOT),
        env=ENV,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_submit_show_and_status_json(tmp_path):
    db = tmp_path / "queue.sqlite"
    job_file = tmp_path / "job.json"
    job_file.write_text(
        json.dumps(
            {
                "id": "cli-job",
                "command": [sys.executable, "-c", "print('ok')"],
                "side_effect": str(tmp_path / "marker.txt"),
            }
        ),
        encoding="utf-8",
    )
    init = run_cli(["init", "--db", db])
    assert init.returncode == 0, init.stderr

    submitted = run_cli(["submit", "--db", db, "--job", job_file])
    assert submitted.returncode == 0, submitted.stderr
    job = json.loads(submitted.stdout)
    for field in (
        "id",
        "command",
        "status",
        "attempts",
        "max_attempts",
        "timeout_sec",
        "side_effect",
        "last_error",
        "created_at",
        "updated_at",
        "next_run_at",
        "started_at",
        "finished_at",
        "lease_owner",
        "lease_expires_at",
        "dead_letter",
        "failure_kind",
    ):
        assert field in job
    assert job["id"] == "cli-job"
    assert job["status"] == "queued"
    assert job["command"] == [sys.executable, "-c", "print('ok')"]

    shown = run_cli(["show", "--db", db, "--id", "cli-job", "--json"])
    assert shown.returncode == 0, shown.stderr
    assert json.loads(shown.stdout)["id"] == "cli-job"

    status = run_cli(["status", "--db", db, "--json"])
    assert status.returncode == 0, status.stderr
    counts = json.loads(status.stdout)
    assert counts["queued"] == 1
    assert counts["running"] == 0
    assert counts["done"] == 0
    assert counts["failed"] == 0
    assert counts["total"] == 1


def test_submit_missing_job_file_fails(tmp_path):
    db = tmp_path / "queue.sqlite"
    proc = run_cli(["submit", "--db", db, "--job", tmp_path / "missing.json"])
    assert proc.returncode != 0
