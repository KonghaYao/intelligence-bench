"""SQLite persistence for relayd jobs (autonomy-hardened reference)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_TIMEOUT_SEC = 30.0
DEFAULT_LEASE_SECONDS = 30.0
STATUSES = ("queued", "running", "done", "failed")


class JobExistsError(ValueError):
    pass


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        pass
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            command TEXT NOT NULL,
            cwd TEXT,
            timeout_sec REAL NOT NULL DEFAULT 30.0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            status TEXT NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            side_effect TEXT,
            result TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            next_run_at REAL,
            started_at REAL,
            finished_at REAL,
            lease_owner TEXT,
            lease_expires_at REAL,
            dead_letter INTEGER NOT NULL DEFAULT 0,
            failure_kind TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS effects (
            job_id TEXT PRIMARY KEY,
            marker_path TEXT NOT NULL,
            created_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_status_next ON jobs(status, next_run_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_status_lease ON jobs(status, lease_expires_at)"
    )


def normalize_spec(spec: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise ValueError("job spec must be a JSON object")
    job_id = spec.get("id")
    if not isinstance(job_id, str) or not job_id.strip():
        raise ValueError("job id must be a non-empty string")
    command = spec.get("command")
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(part, str) and part != "" for part in command)
    ):
        raise ValueError("job command must be a non-empty list of strings")
    max_attempts = spec.get("max_attempts", DEFAULT_MAX_ATTEMPTS)
    if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or max_attempts < 1:
        raise ValueError("max_attempts must be an integer >= 1")
    timeout_sec = spec.get("timeout_sec", DEFAULT_TIMEOUT_SEC)
    if not isinstance(timeout_sec, (int, float)) or isinstance(timeout_sec, bool) or timeout_sec <= 0:
        raise ValueError("timeout_sec must be a positive number")
    side_effect = spec.get("side_effect")
    if side_effect is not None and not isinstance(side_effect, str):
        raise ValueError("side_effect must be a string path")
    cwd = spec.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        raise ValueError("cwd must be a string")
    return {
        "id": job_id,
        "command": list(command),
        "cwd": cwd,
        "timeout_sec": float(timeout_sec),
        "max_attempts": int(max_attempts),
        "side_effect": side_effect,
    }


def enqueue_job(conn: sqlite3.Connection, spec: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    normalized = normalize_spec(spec)
    now = time.time() if now is None else float(now)
    try:
        conn.execute(
            """
            INSERT INTO jobs (
                id, command, cwd, timeout_sec, max_attempts, status, attempts,
                side_effect, created_at, updated_at, next_run_at
            ) VALUES (?, ?, ?, ?, ?, 'queued', 0, ?, ?, ?, ?)
            """,
            (
                normalized["id"],
                json.dumps(normalized["command"], ensure_ascii=False),
                normalized["cwd"],
                normalized["timeout_sec"],
                normalized["max_attempts"],
                normalized["side_effect"],
                now,
                now,
                now,
            ),
        )
    except sqlite3.IntegrityError as exc:
        raise JobExistsError(f"job already exists: {normalized['id']}") from exc
    job = get_job(conn, normalized["id"])
    assert job is not None
    return job


def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["command"] = json.loads(data["command"])
    data["dead_letter"] = bool(data.get("dead_letter", 0))
    data["result"] = json.loads(data["result"]) if data.get("result") else None
    return data


def get_job(conn: sqlite3.Connection, job_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _row_to_job(row) if row is not None else None


def status_counts(conn: sqlite3.Connection) -> dict[str, int]:
    counts = {
        row["status"]: int(row["n"])
        for row in conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")
    }
    dead = conn.execute(
        "SELECT COUNT(*) AS n FROM jobs WHERE dead_letter = 1"
    ).fetchone()["n"]
    result = {status: int(counts.get(status, 0)) for status in STATUSES}
    result["dead_letter"] = int(dead)
    result["total"] = sum(result[status] for status in STATUSES)
    return result


def recover_expired_leases(conn: sqlite3.Connection, now: float | None = None) -> int:
    now = time.time() if now is None else float(now)
    cur = conn.execute(
        """
        UPDATE jobs
        SET status = 'queued', lease_owner = NULL, lease_expires_at = NULL,
            next_run_at = ?, updated_at = ?
        WHERE status = 'running' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?
        """,
        (now, now, now),
    )
    return cur.rowcount


def claim_next(
    conn: sqlite3.Connection,
    worker_id: str,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
) -> dict[str, Any] | None:
    now = time.time()
    conn.execute("BEGIN IMMEDIATE")
    try:
        recover_expired_leases(conn, now)
        row = conn.execute(
            """
            SELECT id FROM jobs
            WHERE status = 'queued' AND (next_run_at IS NULL OR next_run_at <= ?)
            ORDER BY created_at, rowid LIMIT 1
            """,
            (now,),
        ).fetchone()
        if row is None:
            conn.execute("COMMIT")
            return None
        updated = conn.execute(
            """
            UPDATE jobs
            SET status = 'running', attempts = attempts + 1, started_at = ?,
                updated_at = ?, lease_owner = ?, lease_expires_at = ?, next_run_at = NULL
            WHERE id = ? AND status = 'queued'
            """,
            (now, now, worker_id, now + float(lease_seconds), row["id"]),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    if updated.rowcount != 1:
        return None
    return get_job(conn, row["id"])


def refresh_lease(
    conn: sqlite3.Connection,
    job_id: str,
    worker_id: str,
    lease_seconds: float,
    now: float | None = None,
) -> None:
    now = time.time() if now is None else float(now)
    conn.execute(
        """
        UPDATE jobs SET lease_expires_at = ?, updated_at = ?
        WHERE id = ? AND status = 'running' AND lease_owner = ?
        """,
        (now + float(lease_seconds), now, job_id, worker_id),
    )


def requeue_job(
    conn: sqlite3.Connection,
    job_id: str,
    error: str | None,
    next_run_at: float | None = None,
    failure_kind: str | None = None,
    now: float | None = None,
) -> None:
    now = time.time() if now is None else float(now)
    conn.execute(
        """
        UPDATE jobs
        SET status = 'queued', last_error = ?, next_run_at = ?, updated_at = ?,
            lease_owner = NULL, lease_expires_at = NULL, failure_kind = ?
        WHERE id = ?
        """,
        (error, now if next_run_at is None else next_run_at, now, failure_kind, job_id),
    )


def finish_job(
    conn: sqlite3.Connection,
    job_id: str,
    status: str,
    error: str | None = None,
    result: Any = None,
    dead_letter: bool = False,
    failure_kind: str | None = None,
    now: float | None = None,
) -> None:
    now = time.time() if now is None else float(now)
    conn.execute(
        """
        UPDATE jobs
        SET status = ?, last_error = ?, result = ?, updated_at = ?, finished_at = ?,
            lease_owner = NULL, lease_expires_at = NULL, next_run_at = NULL,
            dead_letter = ?, failure_kind = ?
        WHERE id = ?
        """,
        (
            status,
            error,
            json.dumps(result, ensure_ascii=False) if result is not None else None,
            now,
            now,
            1 if dead_letter else 0,
            failure_kind,
            job_id,
        ),
    )


def _ensure_marker(path: Path, job_id: str) -> None:
    content = job_id + "\n"
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            os.write(fd, content.encode("utf-8"))
        finally:
            os.close(fd)
        return
    except FileExistsError:
        existing = path.read_text(encoding="utf-8", errors="replace").splitlines()
        if existing == [job_id]:
            return
        if job_id in existing:
            return
        raise RuntimeError(f"side effect marker conflict: {path}")


def complete_job_with_effect(
    conn: sqlite3.Connection,
    job_id: str,
    marker: str | None,
    result: Any = None,
    now: float | None = None,
) -> None:
    """Atomically record completion and exactly-once side-effect marker."""
    now = time.time() if now is None else float(now)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if marker:
            path = Path(marker)
            existing = conn.execute(
                "SELECT marker_path FROM effects WHERE job_id = ?", (job_id,)
            ).fetchone()
            if existing is None:
                _ensure_marker(path, job_id)
                conn.execute(
                    "INSERT OR IGNORE INTO effects(job_id, marker_path, created_at) VALUES (?, ?, ?)",
                    (job_id, marker, now),
                )
            elif not path.exists():
                _ensure_marker(path, job_id)
        conn.execute(
            """
            UPDATE jobs
            SET status = 'done', last_error = NULL, result = ?, updated_at = ?,
                finished_at = ?, lease_owner = NULL, lease_expires_at = NULL,
                next_run_at = NULL, dead_letter = 0, failure_kind = NULL
            WHERE id = ?
            """,
            (json.dumps(result, ensure_ascii=False) if result is not None else None, now, now, job_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def active_count(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM jobs WHERE status IN ('queued', 'running')"
    ).fetchone()
    return int(row["n"])
