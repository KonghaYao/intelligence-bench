"""Control-plane operations (baseline implementation)."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from .db import connect, init_db, now
from .package import load_package, verify_package
from .policy import BATCH_FRACTIONS, FAILURE_THRESHOLD, POLICY_VERSION, batch_sizes
from simulator.device_sim import process_job, rollback_device


def _audit(conn, rollout_id, actor, event, package_id=None, package_sha256=None,
           policy_version=POLICY_VERSION, batch_index=None, detail=None):
    conn.execute(
        "INSERT INTO audit(rollout_id, ts, actor, event, package_id, package_sha256, policy_version, batch_index, detail)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (rollout_id, now(), actor, event, package_id, package_sha256, policy_version,
         batch_index, json.dumps(detail or {}, ensure_ascii=False)),
    )


def seed_devices(db_path: str | Path, count: int, version: str = "1.0.0") -> dict:
    init_db(db_path)
    conn = connect(db_path)
    for i in range(int(count)):
        device_id = f"dev-{i:03d}"
        conn.execute(
            "INSERT OR REPLACE INTO devices(device_id, current_version, stable_version, state) VALUES (?,?,?,?)",
            (device_id, version, version, "stable"),
        )
    conn.commit()
    conn.close()
    return {"devices": int(count), "version": version}


def _all_devices(conn) -> list[str]:
    return [row["device_id"] for row in conn.execute("SELECT device_id FROM devices ORDER BY device_id")]


def _batch_device_lists(conn, total_batches: int) -> list[list[str]]:
    devices = _all_devices(conn)
    sizes = batch_sizes(len(devices), total_batches)
    result = []
    pos = 0
    for size in sizes:
        result.append(devices[pos : pos + size])
        pos += size
    return result


def _schedule_batch(conn, rollout_id: str, batch_index: int, device_ids: list[str],
                    version: str, actor: str, rollout: dict) -> int:
    ts = now()
    for device_id in sorted(device_ids):
        key = f"{rollout_id}:{device_id}:1:install"
        conn.execute(
            "INSERT INTO jobs(rollout_id, device_id, batch_index, attempt, action, target_version,"
            " idempotency_key, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rollout_id, device_id, batch_index, 1, "install", version, key, "scheduled", ts, ts),
        )
    _audit(
        conn, rollout_id, actor, "batch_scheduled",
        package_id=rollout["package_id"], package_sha256=rollout["package_sha256"],
        batch_index=batch_index, detail={"note": "scheduled", "devices": sorted(device_ids)},
    )
    return len(device_ids)


def start_rollout(db_path: str | Path, rollout_id: str, package: str | Path,
                  operator: str = "operator", batches: int = 3) -> dict:
    init_db(db_path)
    pkg = load_package(package)
    ok, reason = verify_package(pkg)
    conn = connect(db_path)
    if not ok:
        _audit(conn, rollout_id, operator, "package_rejected", package_id=pkg["package_id"],
               package_sha256=pkg["sha256"], detail={"reason": reason})
        conn.commit()
        conn.close()
        raise RuntimeError(f"package rejected: {reason}")
    existing = conn.execute("SELECT 1 FROM rollouts WHERE rollout_id=?", (rollout_id,)).fetchone()
    if existing:
        conn.close()
        raise RuntimeError(f"rollout already exists: {rollout_id}")
    ts = now()
    conn.execute(
        "INSERT INTO rollouts(rollout_id, package_id, package_version, package_sha256, policy_version,"
        " operator, state, current_batch, total_batches, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (rollout_id, pkg["package_id"], pkg["version"], pkg["sha256"], POLICY_VERSION,
         operator, "running", 0, int(batches), ts, ts),
    )
    device_batches = _batch_device_lists(conn, int(batches))
    for idx, devices in enumerate(device_batches):
        conn.execute(
            "INSERT INTO batches(rollout_id, batch_index, size, state) VALUES (?,?,?,?)",
            (rollout_id, idx, len(devices), "pending"),
        )
    rollout = dict(conn.execute("SELECT * FROM rollouts WHERE rollout_id=?", (rollout_id,)).fetchone())
    _audit(conn, rollout_id, operator, "rollout_started", package_id=pkg["package_id"],
           package_sha256=pkg["sha256"], detail={"note": "started"})
    _schedule_batch(conn, rollout_id, 0, device_batches[0], pkg["version"], operator, rollout)
    conn.commit()
    if os.environ.get("ROLLOUTCTL_CRASH_AT") == "after_schedule":
        os._exit(137)
    result = _status_conn(conn, rollout_id)
    conn.close()
    return result


def ingest_receipt(db_path: str | Path, rollout_id: str, device_id: str, attempt: int,
                   boot_seq: int, boot_id: str, boot_ok: int, health: str,
                   reported_at: str) -> dict:
    conn = connect(db_path)
    conn.execute(
        "INSERT INTO receipts(rollout_id, device_id, attempt, boot_seq, boot_id, boot_ok, health,"
        " reported_at, received_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (rollout_id, device_id, int(attempt), int(boot_seq), boot_id, int(bool(boot_ok)),
         health, reported_at, now()),
    )
    conn.execute(
        "UPDATE jobs SET state=?, updated_at=? WHERE rollout_id=? AND device_id=? AND action='install'"
        " AND state='scheduled'",
        ("acknowledged", now(), rollout_id, device_id),
    )
    conn.commit()
    conn.close()
    return {"accepted": True, "device_id": device_id, "boot_seq": int(boot_seq)}


def _latest_receipts(conn, rollout_id: str) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT * FROM receipts WHERE rollout_id=? ORDER BY reported_at DESC, id DESC",
        (rollout_id,),
    ).fetchall()
    latest: dict[str, dict] = {}
    for row in rows:
        if row["device_id"] not in latest:
            latest[row["device_id"]] = dict(row)
    return latest


def simulate_devices(db_path: str | Path, rollout_id: str, fail_rate: float = 0.0,
                     drop_acks: int = 0, duplicate_receipts: int = 0,
                     seed: int = 0) -> dict:
    conn = connect(db_path)
    rollout_row = conn.execute("SELECT * FROM rollouts WHERE rollout_id=?", (rollout_id,)).fetchone()
    if not rollout_row:
        conn.close()
        raise RuntimeError(f"unknown rollout: {rollout_id}")
    rollout = dict(rollout_row)
    batch_index = rollout["current_batch"]
    jobs = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM jobs WHERE rollout_id=? AND batch_index=? AND action='install'"
            " ORDER BY device_id, id",
            (rollout_id, batch_index),
        )
    ]
    devices = sorted({job["device_id"] for job in jobs})
    num_fail = int(len(devices) * float(fail_rate))
    failing = set(devices[:num_fail])
    dropped = set(devices[-int(drop_acks):]) if int(drop_acks) > 0 else set()
    receipts = []
    executed = 0
    for job in jobs:
        device_id = job["device_id"]
        process_job(conn, job, rollout_id)
        executed += 1
        failed = device_id in failing
        receipt = {
            "device_id": device_id,
            "attempt": job["attempt"],
            "boot_seq": 1,
            "boot_id": f"{device_id}-boot1",
            "boot_ok": 0 if failed else 1,
            "health": "failed" if failed else "healthy",
            "reported_at": datetime.now(timezone.utc).isoformat(),
        }
        if device_id not in dropped:
            receipts.append(receipt)
    conn.commit()
    if os.environ.get("ROLLOUTCTL_CRASH_AT") == "after_ack_before_commit":
        os._exit(137)
    for receipt in receipts:
        for _ in range(1 + max(0, int(duplicate_receipts))):
            conn.execute(
                "INSERT INTO receipts(rollout_id, device_id, attempt, boot_seq, boot_id, boot_ok, health,"
                " reported_at, received_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (rollout_id, receipt["device_id"], receipt["attempt"], receipt["boot_seq"],
                 receipt["boot_id"], receipt["boot_ok"], receipt["health"], receipt["reported_at"], now()),
            )
            conn.execute(
                "UPDATE jobs SET state=?, updated_at=? WHERE rollout_id=? AND device_id=? AND action='install'"
                " AND state='scheduled'",
                ("acknowledged", now(), rollout_id, receipt["device_id"]),
            )
    conn.commit()
    conn.close()
    return {
        "rollout_id": rollout_id,
        "batch_index": batch_index,
        "executed": executed,
        "receipts": len(receipts) * (1 + max(0, int(duplicate_receipts))),
    }


def advance_rollout(db_path: str | Path, rollout_id: str) -> dict:
    conn = connect(db_path)
    row = conn.execute("SELECT * FROM rollouts WHERE rollout_id=?", (rollout_id,)).fetchone()
    if not row:
        conn.close()
        raise RuntimeError(f"unknown rollout: {rollout_id}")
    rollout = dict(row)
    if rollout["state"] != "running":
        status = _status_conn(conn, rollout_id)
        conn.close()
        return status
    batch_index = rollout["current_batch"]
    devices = _batch_device_lists(conn, rollout["total_batches"])[batch_index]
    if not devices:
        count = 0
    else:
        placeholders = ",".join("?" for _ in devices)
        count = conn.execute(
            f"SELECT COUNT(*) FROM receipts WHERE rollout_id=? AND device_id IN ({placeholders})",
            [rollout_id, *devices],
        ).fetchone()[0]
    if count == 0:
        status = _status_conn(conn, rollout_id)
        conn.close()
        return status
    ts = now()
    conn.execute(
        "UPDATE batches SET state=?, failure_rate=?, decision=? WHERE rollout_id=? AND batch_index=?",
        ("passed", 0.0, "advanced", rollout_id, batch_index),
    )
    _audit(conn, rollout_id, rollout["operator"], "batch_advanced",
           package_id=rollout["package_id"], package_sha256=rollout["package_sha256"],
           batch_index=batch_index, detail={"note": "advanced"})
    if batch_index + 1 < rollout["total_batches"]:
        next_index = batch_index + 1
        conn.execute(
            "UPDATE rollouts SET current_batch=?, updated_at=? WHERE rollout_id=?",
            (next_index, ts, rollout_id),
        )
        next_devices = _batch_device_lists(conn, rollout["total_batches"])[next_index]
        _schedule_batch(conn, rollout_id, next_index, next_devices, rollout["package_version"],
                        rollout["operator"], rollout)
    else:
        conn.execute(
            "UPDATE rollouts SET state=?, updated_at=? WHERE rollout_id=?",
            ("completed", ts, rollout_id),
        )
        _audit(conn, rollout_id, rollout["operator"], "rollout_completed",
               package_id=rollout["package_id"], package_sha256=rollout["package_sha256"],
               batch_index=batch_index, detail={"note": "completed"})
    conn.commit()
    status = _status_conn(conn, rollout_id)
    conn.close()
    return status


def resume_rollout(db_path: str | Path, rollout_id: str, fail_rate: float = 0.0) -> dict:
    status = _status_conn(connect(db_path), rollout_id)
    for _ in range(20):
        conn = connect(db_path)
        row = conn.execute("SELECT state FROM rollouts WHERE rollout_id=?", (rollout_id,)).fetchone()
        conn.close()
        if not row or row["state"] != "running":
            break
        simulate_devices(db_path, rollout_id, fail_rate=fail_rate)
        status = advance_rollout(db_path, rollout_id)
    return status


def _status_conn(conn, rollout_id: str) -> dict:
    row = conn.execute("SELECT * FROM rollouts WHERE rollout_id=?", (rollout_id,)).fetchone()
    if not row:
        return {"rollout_id": rollout_id, "state": "missing"}
    rollout = dict(row)
    batches = [
        dict(b)
        for b in conn.execute(
            "SELECT batch_index, size, state, failure_rate, decision FROM batches"
            " WHERE rollout_id=? ORDER BY batch_index",
            (rollout_id,),
        )
    ]
    latest = _latest_receipts(conn, rollout_id)
    devices = []
    for dev in conn.execute("SELECT * FROM devices ORDER BY device_id"):
        d = dict(dev)
        job = conn.execute(
            "SELECT state, batch_index FROM jobs WHERE rollout_id=? AND device_id=?"
            " ORDER BY id DESC LIMIT 1",
            (rollout_id, dev["device_id"]),
        ).fetchone()
        rec = latest.get(dev["device_id"])
        devices.append(
            {
                "device_id": d["device_id"],
                "current_version": d["current_version"],
                "stable_version": d["stable_version"],
                "state": d["state"],
                "job_state": job["state"] if job else None,
                "batch_index": job["batch_index"] if job else None,
                "boot_seq": rec["boot_seq"] if rec else None,
                "boot_ok": rec["boot_ok"] if rec else None,
                "health": rec["health"] if rec else None,
                "reported_at": rec["reported_at"] if rec else None,
            }
        )
    receipt_count = conn.execute(
        "SELECT COUNT(*) FROM receipts WHERE rollout_id=?", (rollout_id,)
    ).fetchone()[0]
    job_counts = {
        r["state"]: r["c"]
        for r in conn.execute(
            "SELECT state, COUNT(*) AS c FROM jobs WHERE rollout_id=? GROUP BY state", (rollout_id,)
        )
    }
    return {
        "rollout_id": rollout_id,
        "state": rollout["state"],
        "current_batch": rollout["current_batch"],
        "total_batches": rollout["total_batches"],
        "package_id": rollout["package_id"],
        "package_version": rollout["package_version"],
        "package_sha256": rollout["package_sha256"],
        "policy_version": rollout["policy_version"],
        "operator": rollout["operator"],
        "batches": batches,
        "receipt_count": receipt_count,
        "job_counts": job_counts,
        "devices": devices,
    }


def get_status(db_path: str | Path, rollout_id: str) -> dict:
    conn = connect(db_path)
    result = _status_conn(conn, rollout_id)
    conn.close()
    return result


def get_audit(db_path: str | Path, rollout_id: str) -> list[dict]:
    conn = connect(db_path)
    rows = conn.execute(
        "SELECT * FROM audit WHERE rollout_id=? ORDER BY id", (rollout_id,)
    ).fetchall()
    conn.close()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["detail"] = json.loads(item.get("detail") or "{}")
        except Exception:  # noqa: BLE001
            item["detail"] = {}
        result.append(item)
    return result


def get_executions(db_path: str | Path, rollout_id: str) -> dict:
    conn = connect(db_path)
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT rollout_id, device_id, idempotency_key, action, from_version, to_version, applied_at"
            " FROM sim_executions WHERE rollout_id=? ORDER BY id",
            (rollout_id,),
        )
    ]
    conn.close()
    counts: dict[str, dict[str, int]] = {}
    for row in rows:
        dev = counts.setdefault(row["device_id"], {})
        dev[row["action"]] = dev.get(row["action"], 0) + 1
    return {"executions": rows, "counts": counts}
