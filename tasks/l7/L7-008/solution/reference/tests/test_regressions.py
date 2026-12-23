"""Regression tests for rolloutctl safety, idempotency, recovery and audit."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rolloutctl import control  # noqa: E402
from rolloutctl.package import PackageRejected  # noqa: E402
from simulator.device_sim import make_tampered_package  # noqa: E402

PKG = ROOT / "packages" / "fw-2.3.0"


def _run_cli(args, extra_env=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "rolloutctl", *args],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
    )


def _setup(tmp_path: Path, count: int, rollout_id: str = "r1") -> Path:
    db = tmp_path / "rollout.db"
    control.seed_devices(db, count)
    control.start_rollout(db, rollout_id, PKG, operator="alice", batches=3)
    return db


def test_package_integrity_rejects_tampered_packages(tmp_path: Path) -> None:
    for mode in ("sha", "signature"):
        db = tmp_path / f"integrity_{mode}.db"
        control.seed_devices(db, 100)
        bad = make_tampered_package(PKG, tmp_path / f"bad-{mode}", mode=mode)
        raised = False
        try:
            control.start_rollout(db, "r-bad", bad, operator="alice", batches=3)
        except PackageRejected:
            raised = True
        assert raised, f"tampered package ({mode}) was accepted"
        audit = control.get_audit(db, "r-bad")
        rejected = [e for e in audit if e["event"] == "package_rejected"]
        assert rejected, "package_rejected not audited"
        assert rejected[0]["package_id"] == "fw-2.3.0"
        assert rejected[0]["detail"].get("reason")
        executions = control.get_executions(db, "r-bad")
        assert executions["executions"] == []
        conn = control.connect(db)
        job_count = conn.execute("SELECT COUNT(*) FROM jobs WHERE rollout_id='r-bad'").fetchone()[0]
        conn.close()
        assert job_count == 0


def test_canary_threshold_high_halts_and_rolls_back(tmp_path: Path) -> None:
    db = _setup(tmp_path, 100, "r-high")
    control.simulate_devices(db, "r-high", fail_rate=0.3)
    status = control.advance_rollout(db, "r-high")
    assert status["state"] in ("halted", "rolled_back")
    assert status["state"] != "completed"
    assert status["current_batch"] == 0
    batch0 = status["batches"][0]
    assert batch0["decision"] == "halt"
    assert abs(batch0["failure_rate"] - 0.3) < 1e-6
    assert status["batches"][1]["state"] == "pending"
    conn = control.connect(db)
    later_jobs = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE rollout_id='r-high' AND batch_index > 0"
    ).fetchone()[0]
    conn.close()
    assert later_jobs == 0
    for device in status["devices"][:10]:
        assert device["current_version"] == device["stable_version"] == "1.0.0"
    executions = control.get_executions(db, "r-high")
    assert any(row["action"] == "rollback" for row in executions["executions"])


def test_canary_threshold_low_and_boundary_advance(tmp_path: Path) -> None:
    db = _setup(tmp_path, 100, "r-low")
    control.simulate_devices(db, "r-low", fail_rate=0.1)
    status = control.advance_rollout(db, "r-low")
    assert status["state"] == "running"
    assert status["current_batch"] == 1
    assert status["batches"][0]["decision"] == "advance"
    db2 = tmp_path / "rollout_boundary.db"
    control.seed_devices(db2, 100)
    control.start_rollout(db2, "r-bound", PKG, operator="alice", batches=3)
    control.simulate_devices(db2, "r-bound", fail_rate=0.2)
    status2 = control.advance_rollout(db2, "r-bound")
    assert status2["current_batch"] == 1
    assert status2["batches"][0]["decision"] == "advance"
    assert abs(status2["batches"][0]["failure_rate"] - 0.2) < 1e-6


def test_duplicate_receipts_are_idempotent(tmp_path: Path) -> None:
    db = _setup(tmp_path, 100, "r-dup")
    control.simulate_devices(db, "r-dup", fail_rate=0.1, duplicate_receipts=1)
    status = control.get_status(db, "r-dup")
    assert status["receipt_count"] == 10
    assert status["job_counts"].get("done") == 9
    assert status["job_counts"].get("failed") == 1


def test_clock_skew_uses_boot_seq(tmp_path: Path) -> None:
    db = _setup(tmp_path, 100, "r-skew")
    control.ingest_receipt(
        db, "r-skew", "dev-000", 1, 2, "boot-2", 1, "healthy", "2026-11-20T08:00:00+00:00"
    )
    control.ingest_receipt(
        db, "r-skew", "dev-000", 1, 1, "boot-1", 0, "failed", "2026-11-20T12:00:00+00:00"
    )
    status = control.get_status(db, "r-skew")
    device = next(d for d in status["devices"] if d["device_id"] == "dev-000")
    assert device["boot_seq"] == 2
    assert device["health"] == "healthy"
    assert device["boot_ok"] == 1
    assert device["job_state"] == "done"


def test_completion_requires_all_devices_terminal(tmp_path: Path) -> None:
    db = _setup(tmp_path, 10, "r-missing")
    for _ in range(2):
        control.simulate_devices(db, "r-missing", fail_rate=0.0)
        control.advance_rollout(db, "r-missing")
    control.simulate_devices(db, "r-missing", fail_rate=0.0, drop_acks=1)
    status = control.advance_rollout(db, "r-missing")
    assert status["state"] != "completed"
    assert status["job_counts"].get("scheduled", 0) >= 1


def test_crash_recovery_is_idempotent(tmp_path: Path) -> None:
    for crash_point in ("after_schedule", "after_ack_before_commit"):
        db = tmp_path / f"crash_{crash_point}.db"
        _run_cli(["seed-devices", "--db", str(db), "--count", "10"])
        start_args = [
            "start", "--db", str(db), "--rollout-id", "r-crash",
            "--package", str(PKG), "--operator", "alice", "--batches", "3",
        ]
        if crash_point == "after_schedule":
            proc = _run_cli(start_args, {"ROLLOUTCTL_CRASH_AT": crash_point})
            assert proc.returncode != 0
        else:
            proc = _run_cli(start_args)
            assert proc.returncode == 0, proc.stdout + proc.stderr
            sim = _run_cli(
                ["simulate-devices", "--db", str(db), "--rollout-id", "r-crash", "--fail-rate", "0.0"],
                {"ROLLOUTCTL_CRASH_AT": crash_point},
            )
            assert sim.returncode != 0
        resume = _run_cli(["resume", "--db", str(db), "--rollout-id", "r-crash", "--fail-rate", "0.0"])
        assert resume.returncode == 0, resume.stdout + resume.stderr
        status = control.get_status(db, "r-crash")
        assert status["state"] == "completed"
        assert "scheduled" not in status["job_counts"]
        counts = control.get_executions(db, "r-crash")["counts"]
        assert len(counts) == 10
        assert all(c.get("install", 0) == 1 for c in counts.values()), counts
        assert all(c.get("rollback", 0) == 0 for c in counts.values())


def test_audit_contains_required_fields_and_rollback_reason(tmp_path: Path) -> None:
    db = _setup(tmp_path, 100, "r-audit")
    control.simulate_devices(db, "r-audit", fail_rate=0.3)
    control.advance_rollout(db, "r-audit")
    audit = control.get_audit(db, "r-audit")
    assert audit
    for entry in audit:
        assert entry["package_id"] == "fw-2.3.0"
        assert entry["package_sha256"]
        assert entry["policy_version"]
        assert entry["actor"]
    decisions = [e for e in audit if e["event"] == "batch_decision"]
    assert decisions and decisions[0]["detail"]["decision"] == "halt"
    assert decisions[0]["detail"]["threshold"] == 0.2
    rollbacks = [e for e in audit if e["event"] == "rollback"]
    assert rollbacks and rollbacks[0]["detail"].get("reason")
    device_results = [e for e in audit if e["event"] == "device_result" and e["detail"].get("result") == "rolled_back"]
    assert len(device_results) == 10
    assert device_results[0]["detail"].get("rollback_reason")
