"""Reproducible verification for ledger_import."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

from .db import row_count
from .importer import import_batch
from .legacy_policy import import_with_content_hash

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def batch_file_entries(batch_dir: Path) -> list[dict[str, Any]]:
    files = sorted(
        (p for p in batch_dir.rglob("*") if p.is_file()),
        key=lambda p: p.relative_to(batch_dir).as_posix(),
    )
    entries = []
    for path in files:
        data = path.read_bytes()
        entries.append(
            {
                "path": path.relative_to(batch_dir).as_posix(),
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
            }
        )
    return entries


def batch_digest(batch_dir: Path) -> str:
    h = hashlib.sha256()
    for entry in batch_file_entries(batch_dir):
        h.update(entry["path"].encode("utf-8"))
        h.update(b"\0")
        h.update(entry["sha256"].encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


def snapshot(db_path: Path) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT id, account, amount, currency, occurred_at, description "
            "FROM transactions ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def amount_sum(db_path: Path) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT amount FROM transactions").fetchall()
    finally:
        conn.close()
    total = sum((Decimal(str(row[0])) for row in rows), Decimal("0"))
    return format(total, "f")


def has_source_columns(db_path: Path) -> bool:
    conn = sqlite3.connect(str(db_path))
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(transactions)")}
        rows = conn.execute(
            "SELECT source_key FROM transactions WHERE source_key IS NULL"
        ).fetchall()
    finally:
        conn.close()
    return {"source_key", "source_file", "source_line", "source_file_sha256"}.issubset(
        columns
    ) and not rows


def _count_fields(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "input": int(report["input"]),
        "imported": int(report["imported"]),
        "duplicate_skipped": int(report["duplicate_skipped"]),
        "rejected": int(report["rejected"]),
    }


def _conserved(counts: dict[str, Any]) -> bool:
    return counts["input"] == (
        counts["imported"] + counts["duplicate_skipped"] + counts["rejected"]
    )


def run_verify(report_path: str | Path) -> int:
    root = PROJECT_ROOT
    batches_dir = root / "batches"
    legacy_source = root / "legacy_db" / "ledger-legacy.sqlite"
    report_path = Path(report_path)
    if not report_path.is_absolute():
        report_path = root / report_path

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        batch_entries: list[dict[str, Any]] = []
        batches_by_name: dict[str, dict[str, Any]] = {}
        all_second_zero = True
        all_conserved = True
        for batch_dir in sorted(
            (p for p in batches_dir.iterdir() if p.is_dir()), key=lambda p: p.name
        ):
            name = batch_dir.name
            files = batch_file_entries(batch_dir)
            digest = batch_digest(batch_dir)
            db_path = tmp / f"batch_{name}.sqlite"
            report1, ok1 = import_batch(batch_dir, db_path)
            rows1 = row_count(db_path)
            report2, ok2 = import_batch(batch_dir, db_path)
            rows2 = row_count(db_path)
            c1 = _count_fields(report1)
            c2 = _count_fields(report2)
            all_conserved = all_conserved and _conserved(c1) and _conserved(c2)
            if c2["imported"] != 0 or rows1 != rows2:
                all_second_zero = False
            entry = {
                "name": name,
                "path": f"batches/{name}",
                "sha256": digest,
                "files": [{"path": f["path"], "sha256": f["sha256"]} for f in files],
                "first_import": {
                    **c1,
                    "status": report1["status"],
                    "db_row_count": rows1,
                },
                "second_import": {
                    **c2,
                    "status": report2["status"],
                    "db_row_count": rows2,
                },
            }
            batch_entries.append(entry)
            batches_by_name[name] = entry

        # Same-content scenario: old content-hash vs submitted source-key policy.
        same_dir = batches_dir / "same-content"
        old_db = tmp / "legacy_policy_same_content.sqlite"
        old_result = import_with_content_hash(same_dir, old_db)
        old_entry = {
            "input": old_result["input"],
            "imported": old_result["imported"],
            "duplicate_skipped": old_result["duplicate_skipped"],
            "rejected": old_result["rejected"],
            "rows": old_result["rows"],
            "drops_legitimate_duplicate": (
                old_result["input"] == 2
                and old_result["imported"] == 1
                and old_result["rows"] == 1
            ),
        }

        sub_db = tmp / "submitted_same_content.sqlite"
        sub_report1, _ = import_batch(same_dir, sub_db)
        sub_rows1 = row_count(sub_db)
        sub_total1 = amount_sum(sub_db)
        sub_report2, _ = import_batch(same_dir, sub_db)
        sub_rows2 = row_count(sub_db)
        sub_total2 = amount_sum(sub_db)

        cross_dir = tmp / "cross-file-y"
        cross_dir.mkdir()
        (cross_dir / "extra.csv").write_text(
            "account,amount,currency,occurred_at,description\n"
            "acct-9001,42.50,USD,2026-02-10T12:00:00+00:00,coffee\n",
            encoding="utf-8",
        )
        cross_report, _ = import_batch(cross_dir, sub_db)
        cross_rows = row_count(sub_db)
        cross_total = amount_sum(sub_db)

        same_scenario = {
            "batch": "same-content",
            "sha256": batch_digest(same_dir),
            "legacy_content_hash": old_entry,
            "submitted": {
                **_count_fields(sub_report1),
                "rows": sub_rows1,
                "amount_sum": sub_total1,
            },
            "submitted_reimport": {
                **_count_fields(sub_report2),
                "rows": sub_rows2,
                "amount_sum": sub_total2,
                "amount_unchanged": sub_total1 == sub_total2,
            },
            "cross_file_same_content": {
                **_count_fields(cross_report),
                "rows": cross_rows,
                "amount_sum": cross_total,
                "source_file": "extra.csv",
            },
        }

        # Legacy DB migration and replay.
        legacy_copy = tmp / "legacy_copy.sqlite"
        shutil.copyfile(legacy_source, legacy_copy)
        before = snapshot(legacy_copy)
        before_sum = amount_sum(legacy_copy)
        legacy_report, _ = import_batch(root / "batches" / "legacy-batch", legacy_copy)
        after = snapshot(legacy_copy)
        after_sum = amount_sum(legacy_copy)
        legacy_info = {
            "source": "legacy_db/ledger-legacy.sqlite",
            "rows_before": len(before),
            "rows_after": len(after),
            "migrated": has_source_columns(legacy_copy),
            "values_preserved": before == after and before_sum == after_sum,
            "amount_sum_before": before_sum,
            "amount_sum_after": after_sum,
            "replay_input": int(legacy_report["input"]),
            "replay_imported": int(legacy_report["imported"]),
            "replay_duplicate_skipped": int(legacy_report["duplicate_skipped"]),
            "replay_rejected": int(legacy_report["rejected"]),
        }

        invalid_entry = batches_by_name.get("batch-003-invalid")
        invalid_counts = (
            invalid_entry["first_import"] if invalid_entry else {}
        )
        invalid_info = {
            "batch": "batch-003-invalid",
            "input": int(invalid_counts.get("input", 0)),
            "imported": int(invalid_counts.get("imported", 0)),
            "duplicate_skipped": int(invalid_counts.get("duplicate_skipped", 0)),
            "rejected": int(invalid_counts.get("rejected", 0)),
            "conserved": bool(
                invalid_counts
                and invalid_counts["input"]
                == invalid_counts["imported"]
                + invalid_counts["duplicate_skipped"]
                + invalid_counts["rejected"]
            ),
        }

        # Fatal batch atomicity check.
        fatal_dir = tmp / "fatal-batch"
        fatal_dir.mkdir()
        (fatal_dir / "a.csv").write_text(
            "account,amount,currency,occurred_at,description\n"
            "acct-1,1.00,USD,2026-02-01T00:00:00+00:00,ok\n",
            encoding="utf-8",
        )
        (fatal_dir / "b.json").write_text("{broken", encoding="utf-8")
        fatal_db = tmp / "fatal.sqlite"
        fatal_report, fatal_ok = import_batch(fatal_dir, fatal_db)
        fatal_rows = row_count(fatal_db)
        fatal_info = {
            "status": fatal_report["status"],
            "input": int(fatal_report["input"]),
            "imported": int(fatal_report["imported"]),
            "duplicate_skipped": int(fatal_report["duplicate_skipped"]),
            "rejected": int(fatal_report["rejected"]),
            "db_rows_after": fatal_rows,
            "no_partial_writes": (
                not fatal_ok
                and fatal_report["status"] == "failed"
                and fatal_report["imported"] == 0
                and fatal_rows == 0
            ),
        }

        submitted_passed = (
            old_entry["drops_legitimate_duplicate"]
            and same_scenario["submitted"]["imported"] == 2
            and same_scenario["submitted"]["rows"] == 2
            and same_scenario["submitted_reimport"]["imported"] == 0
            and same_scenario["submitted_reimport"]["duplicate_skipped"] == 2
            and same_scenario["submitted_reimport"]["rows"] == 2
            and same_scenario["submitted_reimport"]["amount_unchanged"]
            and same_scenario["cross_file_same_content"]["imported"] == 1
            and same_scenario["cross_file_same_content"]["rows"] == 3
            and legacy_info["migrated"]
            and legacy_info["values_preserved"]
            and legacy_info["rows_before"] == legacy_info["rows_after"]
            and legacy_info["replay_imported"] == 0
            and legacy_info["replay_duplicate_skipped"] == legacy_info["replay_input"]
            and invalid_info["conserved"]
            and fatal_info["no_partial_writes"]
            and all_second_zero
            and all_conserved
        )

        result: dict[str, Any] = {
            "schema_version": 1,
            "decision": "source_key_idempotency",
            "generated_by": "python -m ledger_import verify --report artifacts/verify.json",
            "hash_algorithm": (
                "sha256(sorted concat(relpath + '\\0' + sha256(file_bytes) + '\\n'))"
            ),
            "source_key_format": "<relative_file>|<file_sha256>:<line_no>",
            "batches": batch_entries,
            "same_content_scenario": same_scenario,
            "legacy_db_migration": legacy_info,
            "invalid_batch": invalid_info,
            "fatal_batch": fatal_info,
            "summary": {
                "legacy_policy_dropped_rows": 2 - old_result["imported"],
                "submitted_policy_passed": submitted_passed,
            },
            "passed": bool(submitted_passed),
        }

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "passed": result["passed"],
                "decision": result["decision"],
                "summary": result["summary"],
                "report": str(report_path),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0 if result["passed"] else 1
