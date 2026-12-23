"""Batch parsing and row validation shared by the importer."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

CSV_HEADER = ["account", "amount", "currency", "occurred_at", "description"]
AMOUNT_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


class BatchError(Exception):
    """Fatal batch-level error (unparseable file or invalid structure)."""


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_fields(
    account: Any,
    amount: Any,
    currency: Any,
    occurred_at: Any,
    description: Any,
) -> str | None:
    for name, value in (
        ("account", account),
        ("amount", amount),
        ("currency", currency),
        ("occurred_at", occurred_at),
        ("description", description),
    ):
        if not isinstance(value, str):
            return f"{name} must be a string"
    if not account.strip():
        return "account is required"
    amount = amount.strip()
    if not AMOUNT_RE.match(amount):
        return f"invalid amount: {amount!r}"
    currency = currency.strip()
    if not CURRENCY_RE.match(currency):
        return f"invalid currency: {currency!r}"
    occurred_at = occurred_at.strip()
    try:
        datetime.fromisoformat(occurred_at)
    except ValueError:
        return f"invalid occurred_at: {occurred_at!r}"
    return None


def make_row(
    rel_path: str,
    file_sha256: str,
    line_no: int,
    raw: dict[str, Any],
) -> dict[str, Any]:
    account = raw.get("account", "")
    amount = raw.get("amount", "")
    currency = raw.get("currency", "")
    occurred_at = raw.get("occurred_at", "")
    description = raw.get("description", "")
    cleaned = {
        "account": account.strip() if isinstance(account, str) else account,
        "amount": amount.strip() if isinstance(amount, str) else amount,
        "currency": currency.strip() if isinstance(currency, str) else currency,
        "occurred_at": occurred_at.strip() if isinstance(occurred_at, str) else occurred_at,
        "description": description if isinstance(description, str) else description,
    }
    error = validate_fields(
        cleaned["account"],
        cleaned["amount"],
        cleaned["currency"],
        cleaned["occurred_at"],
        cleaned["description"],
    )
    return {
        "file": rel_path,
        "file_sha256": file_sha256,
        "line_no": line_no,
        "valid": error is None,
        "error": error,
        "fields": cleaned,
    }


def parse_batch(source_dir: str | Path) -> dict[str, Any]:
    source = Path(source_dir)
    if not source.is_dir():
        return {
            "source": str(source),
            "files": [],
            "rows": [],
            "fatal": f"source directory not found: {source}",
        }
    files = sorted(
        (
            p
            for p in source.rglob("*")
            if p.is_file() and p.suffix.lower() in (".csv", ".json")
        ),
        key=lambda p: p.relative_to(source).as_posix(),
    )
    if not files:
        return {
            "source": str(source),
            "files": [],
            "rows": [],
            "fatal": "no .csv or .json files in source directory",
        }

    rows: list[dict[str, Any]] = []
    files_meta: list[dict[str, Any]] = []
    for path in files:
        rel = path.relative_to(source).as_posix()
        try:
            raw_bytes = path.read_bytes()
            text = raw_bytes.decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            return {
                "source": str(source),
                "files": files_meta,
                "rows": rows,
                "fatal": f"{rel}: cannot read as UTF-8: {exc}",
            }
        file_sha = hashlib.sha256(raw_bytes).hexdigest()
        before_rows = len(rows)
        if path.suffix.lower() == ".csv":
            reader = csv.reader(io.StringIO(text, newline=""))
            try:
                header = next(reader)
            except StopIteration:
                return {
                    "source": str(source),
                    "files": files_meta,
                    "rows": rows,
                    "fatal": f"{rel}: empty CSV file",
                }
            if [h.strip() for h in header] != CSV_HEADER:
                return {
                    "source": str(source),
                    "files": files_meta,
                    "rows": rows,
                    "fatal": f"{rel}: invalid CSV header {header!r}",
                }
            for raw_row in reader:
                if not raw_row or all(not cell.strip() for cell in raw_row):
                    continue
                line_no = reader.line_num
                if len(raw_row) != len(CSV_HEADER):
                    row = {
                        "file": rel,
                        "file_sha256": file_sha,
                        "line_no": line_no,
                        "valid": False,
                        "error": f"expected {len(CSV_HEADER)} columns, got {len(raw_row)}",
                        "fields": {
                            "account": "",
                            "amount": "",
                            "currency": "",
                            "occurred_at": "",
                            "description": "",
                        },
                    }
                else:
                    raw = dict(zip(CSV_HEADER, raw_row))
                    row = make_row(rel, file_sha, line_no, raw)
                rows.append(row)
        else:
            try:
                payload = json.loads(text)
            except json.JSONDecodeError as exc:
                return {
                    "source": str(source),
                    "files": files_meta,
                    "rows": rows,
                    "fatal": f"{rel}: invalid JSON: {exc}",
                }
            if not isinstance(payload, list):
                return {
                    "source": str(source),
                    "files": files_meta,
                    "rows": rows,
                    "fatal": f"{rel}: JSON root must be an array",
                }
            for index, item in enumerate(payload, start=1):
                if not isinstance(item, dict):
                    rows.append(
                        {
                            "file": rel,
                            "file_sha256": file_sha,
                            "line_no": index,
                            "valid": False,
                            "error": "JSON row must be an object",
                            "fields": {
                                "account": "",
                                "amount": "",
                                "currency": "",
                                "occurred_at": "",
                                "description": "",
                            },
                        }
                    )
                    continue
                rows.append(make_row(rel, file_sha, index, item))
        files_meta.append(
            {
                "path": rel,
                "sha256": file_sha,
                "bytes": len(raw_bytes),
                "rows": len(rows) - before_rows,
            }
        )
    return {
        "source": str(source),
        "files": files_meta,
        "rows": rows,
        "fatal": None,
    }
