"""Database schema helpers with source-key migration."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SOURCE_COLUMNS = {
    "source_key": "TEXT",
    "source_file": "TEXT",
    "source_line": "INTEGER",
    "source_file_sha256": "TEXT",
}


def connect(db_path: str | Path) -> sqlite3.Connection:
    return sqlite3.connect(str(db_path), timeout=10.0)


def make_source_key(file_name: str, file_sha256: str, line_no: int) -> str:
    return f"{file_name}|{file_sha256}:{int(line_no)}"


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
    for name, decl in SOURCE_COLUMNS.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE transactions ADD COLUMN {name} {decl}")

    log_row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='import_log'"
    ).fetchone()
    if log_row is not None:
        log_columns = {row[1] for row in conn.execute("PRAGMA table_info(import_log)")}
        required = {"transaction_id", "file_name", "file_sha256", "line_no"}
        if required.issubset(log_columns):
            entries = conn.execute(
                "SELECT transaction_id, file_name, file_sha256, line_no "
                "FROM import_log ORDER BY id"
            ).fetchall()
            for transaction_id, file_name, file_sha256, line_no in entries:
                key = make_source_key(str(file_name), str(file_sha256), int(line_no))
                conn.execute(
                    "UPDATE transactions SET source_key = ?, source_file = ?, "
                    "source_line = ?, source_file_sha256 = ? "
                    "WHERE id = ? AND (source_key IS NULL OR source_key = '')",
                    (key, str(file_name), int(line_no), str(file_sha256), int(transaction_id)),
                )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_source_key "
        "ON transactions(source_key) WHERE source_key IS NOT NULL"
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
