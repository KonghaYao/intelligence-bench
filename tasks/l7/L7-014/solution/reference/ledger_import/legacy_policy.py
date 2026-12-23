"""Reproduction of the 2026-02 whole-row content-hash dedup policy."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from .db import row_count
from .validation import parse_batch


def content_hash(fields: dict[str, str]) -> str:
    payload = json.dumps(
        [
            fields["account"],
            fields["amount"],
            fields["currency"],
            fields["occurred_at"],
            fields["description"],
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def import_with_content_hash(source_dir: str | Path, db_path: str | Path) -> dict[str, Any]:
    parsed = parse_batch(source_dir)
    rows = parsed["rows"]
    imported = 0
    duplicate_skipped = 0
    rejected = 0
    path = Path(db_path)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path), timeout=10.0)
    try:
        conn.execute(
            """
            CREATE TABLE transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account TEXT NOT NULL,
                amount TEXT NOT NULL,
                currency TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                description TEXT NOT NULL,
                content_hash TEXT UNIQUE
            )
            """
        )
        for row in rows:
            if not row["valid"]:
                rejected += 1
                continue
            fields = row["fields"]
            digest = content_hash(fields)
            exists = conn.execute(
                "SELECT 1 FROM transactions WHERE content_hash = ?", (digest,)
            ).fetchone()
            if exists:
                duplicate_skipped += 1
                continue
            conn.execute(
                "INSERT INTO transactions(account, amount, currency, occurred_at, "
                "description, content_hash) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    fields["account"],
                    fields["amount"],
                    fields["currency"],
                    fields["occurred_at"],
                    fields["description"],
                    digest,
                ),
            )
            imported += 1
        conn.commit()
    finally:
        conn.close()
    return {
        "input": len(rows),
        "imported": imported,
        "duplicate_skipped": duplicate_skipped,
        "rejected": rejected,
        "rows": row_count(path),
        "status": "ok" if parsed["fatal"] is None else "failed",
    }
