"""Existing happy-path tests for rolloutctl."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rolloutctl import control  # noqa: E402
from rolloutctl.db import init_db  # noqa: E402


def _run(args):
    return subprocess.run(
        [sys.executable, "-m", "rolloutctl", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_ideal_rollout_completes(tmp_path: Path) -> None:
    db = tmp_path / "rollout.db"
    pkg = ROOT / "packages" / "fw-2.3.0"
    assert _run(["init", "--db", str(db)]).returncode == 0
    assert _run(["seed-devices", "--db", str(db), "--count", "10"]).returncode == 0
    proc = _run([
        "start", "--db", str(db), "--rollout-id", "r-ideal",
        "--package", str(pkg), "--operator", "tester", "--batches", "3",
    ])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for _ in range(3):
        sim = _run([
            "simulate-devices", "--db", str(db), "--rollout-id", "r-ideal",
            "--fail-rate", "0.0",
        ])
        assert sim.returncode == 0, sim.stdout + sim.stderr
        adv = _run(["advance", "--db", str(db), "--rollout-id", "r-ideal"])
        assert adv.returncode == 0, adv.stdout + adv.stderr
    status = control.get_status(db, "r-ideal")
    assert status["state"] == "completed"
    assert status["receipt_count"] == 10
    audit = control.get_audit(db, "r-ideal")
    assert audit and any(e["event"] == "rollout_completed" for e in audit)


def test_status_and_audit_json_fields(tmp_path: Path) -> None:
    db = tmp_path / "rollout.db"
    init_db(db)
    control.seed_devices(db, 3)
    control.start_rollout(db, "r2", ROOT / "packages" / "fw-2.3.0", operator="alice", batches=3)
    status = control.get_status(db, "r2")
    assert status["state"] == "running"
    assert status["total_batches"] == 3
    assert len(status["devices"]) == 3
    audit = control.get_audit(db, "r2")
    assert any(e["event"] == "rollout_started" for e in audit)
