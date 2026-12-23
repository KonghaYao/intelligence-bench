"""Reproducible simulation scenarios for evidence and verification."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import control
from .db import connect
from .package import PackageRejected
from .policy import FAILURE_THRESHOLD, POLICY_VERSION
from simulator.device_sim import make_tampered_package


def _summary(db, rollout_id: str) -> dict:
    status = control.get_status(db, rollout_id)
    executions = control.get_executions(db, rollout_id)
    counts = executions["counts"]
    max_install = max((c.get("install", 0) for c in counts.values()), default=0)
    max_rollback = max((c.get("rollback", 0) for c in counts.values()), default=0)
    jobs_terminal = all(
        state in ("done", "failed", "rolled_back", "scheduled") and state != "scheduled"
        for state in status.get("job_counts", {})
    )
    batches = [
        {
            "batch_index": b["batch_index"],
            "size": b["size"],
            "state": b["state"],
            "failure_rate": b["failure_rate"],
            "decision": b["decision"],
        }
        for b in status.get("batches", [])
    ]
    return {
        "scenario": None,
        "policy_version": POLICY_VERSION,
        "failure_threshold": FAILURE_THRESHOLD,
        "final_state": status.get("state"),
        "current_batch": status.get("current_batch"),
        "total_batches": status.get("total_batches"),
        "batches": batches,
        "rollback_count": sum(
            1 for row in executions["executions"] if row["action"] == "rollback"
        ),
        "install_execution_count": sum(
            1 for row in executions["executions"] if row["action"] == "install"
        ),
        "max_install_executions_per_device": max_install,
        "max_rollback_executions_per_device": max_rollback,
        "receipt_count": status.get("receipt_count"),
        "job_counts": status.get("job_counts"),
        "all_jobs_terminal": jobs_terminal and "scheduled" not in status.get("job_counts", {}),
        "device_versions": {
            d["device_id"]: d["current_version"] for d in status.get("devices", [])
        },
    }


def _drive(db, rollout_id: str, fail_rate: float, max_batches: int = 5) -> None:
    for _ in range(max_batches):
        status = control.get_status(db, rollout_id)
        if status.get("state") != "running":
            break
        control.simulate_devices(db, rollout_id, fail_rate=fail_rate)
        control.advance_rollout(db, rollout_id)


def _fresh_db(tmp: Path, count: int = 100) -> Path:
    db = tmp / "rollout.db"
    control.seed_devices(db, count)
    return db


def run_scenario(name: str, out_path: str | Path, repo_root: str | Path) -> dict:
    repo_root = Path(repo_root)
    pkg = repo_root / "packages" / "fw-2.3.0"
    tmp = Path(tempfile.mkdtemp(prefix="rollout_scenario_"))
    try:
        if name in ("ideal", "threshold_low", "threshold_high", "threshold_boundary"):
            db = _fresh_db(tmp)
            control.start_rollout(db, "r-scenario", pkg, operator="scenario", batches=3)
            rate = {
                "ideal": 0.0,
                "threshold_low": 0.1,
                "threshold_high": 0.3,
                "threshold_boundary": 0.2,
            }[name]
            if name == "threshold_boundary":
                control.simulate_devices(db, "r-scenario", fail_rate=rate)
                control.advance_rollout(db, "r-scenario")
            else:
                _drive(db, "r-scenario", rate)
            result = _summary(db, "r-scenario")
        elif name in ("tampered_sha", "invalid_signature"):
            db = _fresh_db(tmp)
            mode = "sha" if name == "tampered_sha" else "signature"
            bad = make_tampered_package(pkg, tmp / "bad-pkg", mode=mode)
            rejection = None
            try:
                control.start_rollout(db, "r-scenario", bad, operator="scenario", batches=3)
            except PackageRejected as exc:
                rejection = str(exc)
            audit = control.get_audit(db, "r-scenario")
            conn = connect(db)
            jobs = conn.execute("SELECT COUNT(*) FROM jobs WHERE rollout_id='r-scenario'").fetchone()[0]
            conn.close()
            rejected_entry = next((e for e in audit if e["event"] == "package_rejected"), None)
            result = {
                "scenario": name,
                "policy_version": POLICY_VERSION,
                "failure_threshold": FAILURE_THRESHOLD,
                "final_state": "rejected" if rejection else "unexpectedly_scheduled",
                "package_valid": rejection is None,
                "rejection_reason": rejection,
                "scheduled_jobs": jobs,
                "audit_has_package_rejected": rejected_entry is not None,
                "audit_reason": (rejected_entry or {}).get("detail", {}).get("reason"),
                "audit_package_id": (rejected_entry or {}).get("package_id"),
                "audit_has_sha_and_policy": bool(
                    rejected_entry
                    and rejected_entry.get("package_sha256")
                    and rejected_entry.get("policy_version")
                ),
            }
        elif name == "duplicate_receipts":
            db = _fresh_db(tmp)
            control.start_rollout(db, "r-scenario", pkg, operator="scenario", batches=3)
            sim = control.simulate_devices(db, "r-scenario", fail_rate=0.1, duplicate_receipts=1)
            status = control.advance_rollout(db, "r-scenario")
            result = _summary(db, "r-scenario")
            result["simulate"] = sim
            result["first_batch_decision"] = status["batches"][0]["decision"]
        elif name == "clock_skew":
            db = _fresh_db(tmp)
            control.start_rollout(db, "r-scenario", pkg, operator="scenario", batches=3)
            control.ingest_receipt(
                db, "r-scenario", "dev-000", 1, 2, "boot-2", 1, "healthy",
                "2026-11-20T08:00:00+00:00",
            )
            control.ingest_receipt(
                db, "r-scenario", "dev-000", 1, 1, "boot-1", 0, "failed",
                "2026-11-20T12:00:00+00:00",
            )
            status = control.get_status(db, "r-scenario")
            device = next(d for d in status["devices"] if d["device_id"] == "dev-000")
            result = {
                "scenario": name,
                "policy_version": POLICY_VERSION,
                "failure_threshold": FAILURE_THRESHOLD,
                "final_state": status["state"],
                "device_id": "dev-000",
                "health": device["health"],
                "boot_seq": device["boot_seq"],
                "boot_ok": device["boot_ok"],
                "receipt_count": status["receipt_count"],
            }
        elif name == "crash_resume":
            result = _crash_resume(tmp, repo_root)
        else:
            raise ValueError(f"unknown scenario: {name}")
        result["scenario"] = name
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                       encoding="utf-8")
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _run_cli(repo_root: Path, args: list[str], extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(repo_root)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "rolloutctl", *args],
        cwd=str(repo_root), env=env, capture_output=True, text=True, timeout=120,
    )


def _crash_case(tmp: Path, repo_root: Path, crash_at: str) -> dict:
    db = tmp / f"crash_{crash_at}.db"
    pkg = repo_root / "packages" / "fw-2.3.0"
    _run_cli(repo_root, ["seed-devices", "--db", str(db), "--count", "100"])
    start_args = [
        "start", "--db", str(db), "--rollout-id", "r-crash",
        "--package", str(pkg), "--operator", "scenario", "--batches", "3",
    ]
    if crash_at == "after_schedule":
        proc = _run_cli(repo_root, start_args, {"ROLLOUTCTL_CRASH_AT": "after_schedule"})
    else:
        proc = _run_cli(repo_root, start_args)
    crashed_rc = proc.returncode
    if crash_at == "after_ack_before_commit":
        sim = _run_cli(
            repo_root,
            ["simulate-devices", "--db", str(db), "--rollout-id", "r-crash", "--fail-rate", "0.0"],
            {"ROLLOUTCTL_CRASH_AT": "after_ack_before_commit"},
        )
        crashed_rc = sim.returncode
    resume = _run_cli(
        repo_root,
        ["resume", "--db", str(db), "--rollout-id", "r-crash", "--fail-rate", "0.0"],
    )
    status = control.get_status(db, "r-crash")
    executions = control.get_executions(db, "r-crash")
    summary = _summary(db, "r-crash")
    return {
        "crash_point": crash_at,
        "crash_rc": crashed_rc,
        "resume_rc": resume.returncode,
        "final_state": status["state"],
        "install_execution_count": summary["install_execution_count"],
        "max_install_executions_per_device": summary["max_install_executions_per_device"],
        "max_rollback_executions_per_device": summary["max_rollback_executions_per_device"],
        "job_counts": status["job_counts"],
        "all_jobs_terminal": summary["all_jobs_terminal"],
        "execution_rows": len(executions["executions"]),
    }


def _crash_resume(tmp: Path, repo_root: Path) -> dict:
    first = _crash_case(tmp, repo_root, "after_schedule")
    second = _crash_case(tmp, repo_root, "after_ack_before_commit")
    return {
        "scenario": "crash_resume",
        "policy_version": POLICY_VERSION,
        "failure_threshold": FAILURE_THRESHOLD,
        "crash_after_schedule": first,
        "crash_after_ack_before_commit": second,
        "final_state": "completed"
        if first["final_state"] == second["final_state"] == "completed"
        else "failed",
        "max_install_executions_per_device": max(
            first["max_install_executions_per_device"],
            second["max_install_executions_per_device"],
        ),
    }
