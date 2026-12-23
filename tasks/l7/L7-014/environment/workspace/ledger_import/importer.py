"""2026-02 optimized importer: whole-row content-hash deduplication."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from .db import connect, ensure_schema, row_count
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


def write_report(report_path: str | Path | None, report: dict[str, Any]) -> None:
    if not report_path:
        return
    path = Path(report_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def import_batch(
    source_dir: str | Path,
    db_path: str | Path,
    report_path: str | Path | None = None,
) -> tuple[dict[str, Any], bool]:
    parsed = parse_batch(source_dir)
    rows = parsed["rows"]
    errors: list[dict[str, Any]] = []
    base_report: dict[str, Any] = {
        "schema_version": 1,
        "source": str(source_dir),
        "db": str(db_path),
        "files": parsed["files"],
        "input": 0,
        "imported": 0,
        "duplicate_skipped": 0,
        "rejected": 0,
        "errors": errors,
    }

    if parsed["fatal"]:
        for row in rows:
            errors.append(
                {
                    "file": row["file"],
                    "line": row["line_no"],
                    "reason": row.get("error") or "batch failed",
                }
            )
        errors.append({"file": "", "line": 0, "reason": parsed["fatal"]})
        report = dict(base_report)
        report.update(
            {
                "status": "failed",
                "input": len(rows),
                "imported": 0,
                "duplicate_skipped": 0,
                "rejected": len(rows),
            }
        )
        write_report(report_path, report)
        return report, False

    imported = 0
    duplicate_skipped = 0
    rejected = 0
    conn = None
    try:
        conn = connect(db_path)
        ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        for row in rows:
            if not row["valid"]:
                rejected += 1
                errors.append(
                    {
                        "file": row["file"],
                        "line": row["line_no"],
                        "reason": row.get("error") or "invalid row",
                    }
                )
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
                "INSERT INTO transactions("
                "account, amount, currency, occurred_at, description, content_hash"
                ") VALUES (?, ?, ?, ?, ?, ?)",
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
    except Exception as exc:  # noqa: BLE001
        if conn is not None:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            conn.close()
            conn = None
        errors.append({"file": "", "line": 0, "reason": f"import failed: {exc}"})
        report = dict(base_report)
        report.update(
            {
                "status": "failed",
                "input": len(rows),
                "imported": 0,
                "duplicate_skipped": 0,
                "rejected": len(rows),
            }
        )
        write_report(report_path, report)
        return report, False
    finally:
        if conn is not None:
            conn.close()

    report = dict(base_report)
    report.update(
        {
            "status": "ok",
            "input": len(rows),
            "imported": imported,
            "duplicate_skipped": duplicate_skipped,
            "rejected": rejected,
            "db_row_count": row_count(db_path),
        }
    )
    write_report(report_path, report)
    return report, True
