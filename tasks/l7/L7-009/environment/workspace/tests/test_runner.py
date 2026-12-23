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


def test_run_successful_job_with_side_effect(tmp_path):
    db = tmp_path / "queue.sqlite"
    marker = tmp_path / "side-effect.txt"
    job_file = tmp_path / "job.json"
    job_file.write_text(
        json.dumps(
            {
                "id": "ok-job",
                "command": [sys.executable, "-c", "print('done')"],
                "side_effect": str(marker),
                "max_attempts": 2,
            }
        ),
        encoding="utf-8",
    )
    assert run_cli(["init", "--db", db]).returncode == 0
    assert run_cli(["submit", "--db", db, "--job", job_file]).returncode == 0

    result = run_cli(
        [
            "run",
            "--db",
            db,
            "--workers",
            "1",
            "--log-dir",
            tmp_path / "logs",
        ],
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    shown = run_cli(["show", "--db", db, "--id", "ok-job"])
    assert shown.returncode == 0, shown.stderr
    job = json.loads(shown.stdout)
    assert job["status"] == "done"
    assert job["attempts"] == 1
    assert job["finished_at"] is not None
    assert marker.read_text(encoding="utf-8").splitlines() == ["ok-job"]
    status = json.loads(run_cli(["status", "--db", db, "--json"]).stdout)
    assert status["done"] == 1
    assert status["running"] == 0
    assert status["total"] == 1


def test_run_multiple_jobs_with_two_workers(tmp_path):
    db = tmp_path / "queue.sqlite"
    batch = tmp_path / "batch.jsonl"
    lines = []
    for index in range(4):
        lines.append(
            json.dumps(
                {
                    "id": f"multi-{index}",
                    "command": [sys.executable, "-c", "pass"],
                    "side_effect": str(tmp_path / f"marker-{index}"),
                }
            )
        )
    batch.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert run_cli(["init", "--db", db]).returncode == 0
    submitted = run_cli(["submit", "--db", db, "--batch", batch])
    assert submitted.returncode == 0, submitted.stderr
    assert json.loads(submitted.stdout)["submitted"] == 4

    result = run_cli(
        [
            "run",
            "--db",
            db,
            "--workers",
            "2",
            "--log-dir",
            tmp_path / "logs",
        ],
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    status = json.loads(run_cli(["status", "--db", db, "--json"]).stdout)
    assert status["done"] == 4
    assert status["total"] == 4
    for index in range(4):
        assert (tmp_path / f"marker-{index}").read_text(encoding="utf-8").splitlines() == [
            f"multi-{index}"
        ]
