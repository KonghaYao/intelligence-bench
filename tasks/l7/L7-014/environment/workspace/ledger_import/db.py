"""Database schema helpers (current optimized version with content_hash)."""

from __future__ import annotations

import sqlite3
from pathlib import Path


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account TEXT NOT NULL,
            amount TEXT NOT NULL,
            currency TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            description TEXT NOT NULL
        )
        """
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(transactions)")}
    if "content_hash" not in columns:
        conn.execute("ALTER TABLE transactions ADD COLUMN content_hash TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_content_hash "
        "ON transactions(content_hash)"
    )


def row_count(db_path: str | Path) -> int:
    path = Path(db_path)
    if not path.exists():
        return 0
    conn = connect(path)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0])
    finally:
        conn.close()
