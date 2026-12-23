"""SQLite schema helpers for rolloutctl (reference)."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    device_id TEXT PRIMARY KEY,
    current_version TEXT NOT NULL,
    stable_version TEXT NOT NULL,
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rollouts (
    rollout_id TEXT PRIMARY KEY,
    package_id TEXT NOT NULL,
    package_version TEXT NOT NULL,
    package_sha256 TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    operator TEXT NOT NULL,
    state TEXT NOT NULL,
    current_batch INTEGER NOT NULL,
    total_batches INTEGER NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS batches (
    rollout_id TEXT NOT NULL,
    batch_index INTEGER NOT NULL,
    size INTEGER NOT NULL,
    state TEXT NOT NULL,
    failure_rate REAL,
    decision TEXT,
    PRIMARY KEY (rollout_id, batch_index)
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rollout_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    batch_index INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    action TEXT NOT NULL,
    target_version TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rollout_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    boot_seq INTEGER NOT NULL,
    boot_id TEXT NOT NULL,
    boot_ok INTEGER NOT NULL,
    health TEXT NOT NULL,
    reported_at TEXT NOT NULL,
    received_at REAL NOT NULL,
    UNIQUE (rollout_id, device_id, attempt, boot_seq)
);
CREATE TABLE IF NOT EXISTS sim_executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rollout_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    action TEXT NOT NULL,
    from_version TEXT NOT NULL,
    to_version TEXT NOT NULL,
    applied_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rollout_id TEXT NOT NULL,
    ts REAL NOT NULL,
    actor TEXT NOT NULL,
    event TEXT NOT NULL,
    package_id TEXT,
    package_sha256 TEXT,
    policy_version TEXT,
    batch_index INTEGER,
    detail TEXT
);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: str | Path) -> None:
    conn = connect(db_path)
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()


def now() -> float:
    return time.time()
