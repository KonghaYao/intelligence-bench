"""Device simulator primitives with idempotent execution keys (reference)."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import time
from pathlib import Path


def process_job(conn: sqlite3.Connection, job: sqlite3.Row, rollout_id: str) -> dict:
    """Apply a scheduled install once per idempotency key."""
    now = time.time()
    key = job["idempotency_key"]
    existing = conn.execute(
        "SELECT * FROM sim_executions WHERE idempotency_key=?", (key,)
    ).fetchone()
    if existing:
        return {
            "device_id": job["device_id"],
            "action": job["action"],
            "to_version": existing["to_version"],
            "deduplicated": True,
        }
    row = conn.execute(
        "SELECT current_version, stable_version FROM devices WHERE device_id=?",
        (job["device_id"],),
    ).fetchone()
    from_version = row["current_version"] if row else "unknown"
    to_version = job["target_version"]
    conn.execute(
        "INSERT INTO sim_executions(rollout_id, device_id, idempotency_key, action, from_version, to_version, applied_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (rollout_id, job["device_id"], key, job["action"], from_version, to_version, now),
    )
    conn.execute(
        "UPDATE devices SET current_version=?, state=? WHERE device_id=?",
        (to_version, "updated", job["device_id"]),
    )
    return {
        "device_id": job["device_id"],
        "action": job["action"],
        "to_version": to_version,
        "deduplicated": False,
    }


def rollback_device(conn: sqlite3.Connection, rollout_id: str, device_id: str,
                    target_version: str, action: str = "rollback", attempt: int = 1) -> dict:
    now = time.time()
    key = f"{rollout_id}:{device_id}:{attempt}:{action}"
    existing = conn.execute(
        "SELECT * FROM sim_executions WHERE idempotency_key=?", (key,)
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE devices SET current_version=?, state=? WHERE device_id=?",
            (target_version, "stable", device_id),
        )
        return {"device_id": device_id, "action": "rollback", "deduplicated": True}
    row = conn.execute(
        "SELECT current_version FROM devices WHERE device_id=?", (device_id,)
    ).fetchone()
    from_version = row["current_version"] if row else "unknown"
    conn.execute(
        "INSERT INTO sim_executions(rollout_id, device_id, idempotency_key, action, from_version, to_version, applied_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (rollout_id, device_id, key, "rollback", from_version, target_version, now),
    )
    conn.execute(
        "UPDATE devices SET current_version=?, state=? WHERE device_id=?",
        (target_version, "stable", device_id),
    )
    return {"device_id": device_id, "action": "rollback", "deduplicated": False}


def sha256_file(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sign_package(manifest: dict, key: str) -> str:
    message = f"{manifest['package_id']}:{manifest['version']}:{manifest['sha256']}"
    return hmac.new(key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def make_tampered_package(src: str | Path, dest: str | Path, mode: str = "sha") -> Path:
    import shutil

    src = Path(src)
    dest = Path(dest)
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
    mpath = dest / "manifest.json"
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    if mode == "sha":
        manifest["sha256"] = "0" * 64
    elif mode == "signature":
        manifest["signature"] = "0" * 64
    else:
        raise ValueError(f"unknown tamper mode: {mode}")
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return dest
