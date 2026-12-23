"""Structural and semantic verification of a logmill archive."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .ingest import canonical_json, parse_timestamp_utc

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HOUR_RE = re.compile(r"^\d{2}\.jsonl$")
REQUIRED_FIELDS = ("timestamp", "level", "message")
QUARANTINE_DIR = "_quarantine"


def verify_archive(archive_root: Path) -> list[str]:
    if not archive_root.is_dir():
        return [f"missing archive directory: {archive_root}"]
    errors: list[str] = []
    for path in sorted(archive_root.rglob("*.jsonl")):
        rel = path.relative_to(archive_root)
        if rel.parts and rel.parts[0] == QUARANTINE_DIR:
            continue
        parts = rel.parts
        if len(parts) != 3 or not DATE_RE.match(parts[1]) or not HOUR_RE.match(parts[2]):
            errors.append(f"unexpected archive path: {rel.as_posix()}")
            continue
        hour = parts[2][:2]
        if not ("00" <= hour <= "23"):
            errors.append(f"{rel.as_posix()}: invalid hour bucket")
            continue
        seen: set[str] = set()
        try:
            with path.open("r", encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, start=1):
                    text = line.strip()
                    if not text:
                        continue
                    try:
                        record = json.loads(text)
                    except ValueError as exc:
                        errors.append(f"{rel.as_posix()}:{lineno}: invalid JSON ({exc})")
                        continue
                    if not isinstance(record, dict):
                        errors.append(f"{rel.as_posix()}:{lineno}: record is not an object")
                        continue
                    missing = [field for field in REQUIRED_FIELDS if field not in record]
                    if missing:
                        errors.append(
                            f"{rel.as_posix()}:{lineno}: missing field {missing[0]!r}"
                        )
                        continue
                    if not isinstance(record["timestamp"], str) or not isinstance(
                        record["level"], str
                    ) or not isinstance(record["message"], str):
                        errors.append(
                            f"{rel.as_posix()}:{lineno}: invalid field types"
                        )
                        continue
                    try:
                        moment = parse_timestamp_utc(record["timestamp"])
                    except ValueError as exc:
                        errors.append(f"{rel.as_posix()}:{lineno}: {exc}")
                        continue
                    expected_date = moment.strftime("%Y-%m-%d")
                    expected_hour = moment.strftime("%H")
                    if expected_date != parts[1] or expected_hour != hour:
                        errors.append(
                            f"{rel.as_posix()}:{lineno}: timestamp bucket mismatch "
                            f"(expected {expected_date}/{expected_hour})"
                        )
                        continue
                    canonical = canonical_json(record)
                    if canonical in seen:
                        errors.append(f"{rel.as_posix()}:{lineno}: duplicate record")
                        continue
                    seen.add(canonical)
        except OSError as exc:
            errors.append(f"{rel.as_posix()}: cannot read ({exc})")
    return errors
