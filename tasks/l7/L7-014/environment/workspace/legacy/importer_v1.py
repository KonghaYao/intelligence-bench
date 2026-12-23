"""Legacy v1 importer retained for comparison (inserts every row, records import_log)."""

from __future__ import annotations

import csv
import hashlib
import sqlite3
from pathlib import Path

from ledger_import.validation import CSV_HEADER


def import_v1(source_dir: str | Path, db_path: str | Path) -> int:
    source = Path(source_dir)
    conn = sqlite3.connect(str(db_path))
    try:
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
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS import_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_name TEXT NOT NULL,
                file_name TEXT NOT NULL,
                file_sha256 TEXT NOT NULL,
                line_no INTEGER NOT NULL,
                transaction_id INTEGER NOT NULL,
                imported_at TEXT NOT NULL
            )
            """
        )
        inserted = 0
        for path in sorted(source.glob("*.csv")):
            raw = path.read_bytes()
            file_sha = hashlib.sha256(raw).hexdigest()
            reader = csv.reader(raw.decode("utf-8").splitlines())
            header = next(reader)
            if header != CSV_HEADER:
                raise ValueError(f"invalid header in {path}")
            for row in reader:
                if not row:
                    continue
                cur = conn.execute(
                    "INSERT INTO transactions(account, amount, currency, occurred_at, description) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (row[0], row[1], row[2], row[3], row[4]),
                )
                conn.execute(
                    "INSERT INTO import_log(batch_name, file_name, file_sha256, line_no, "
                    "transaction_id, imported_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        source.name,
                        path.name,
                        file_sha,
                        reader.line_num,
                        cur.lastrowid,
                        "2026-01-15T00:00:00+00:00",
                    ),
                )
                inserted += 1
        conn.commit()
        return inserted
    finally:
        conn.close()
