"""Structural verification of a logmill archive."""

from __future__ import annotations

import json
import re
from pathlib import Path

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HOUR_RE = re.compile(r"^\d{2}\.jsonl$")
REQUIRED_FIELDS = ("timestamp", "level", "message")


def verify_archive(archive_root: Path) -> list[str]:
    if not archive_root.is_dir():
        return [f"missing archive directory: {archive_root}"]
    errors: list[str] = []
    for path in sorted(archive_root.rglob("*.jsonl")):
        rel = path.relative_to(archive_root)
        if rel.parts and rel.parts[0] == "_quarantine":
            continue
        parts = rel.parts
        if len(parts) != 3 or not DATE_RE.match(parts[1]) or not HOUR_RE.match(parts[2]):
            errors.append(f"unexpected archive path: {rel.as_posix()}")
            continue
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
                    for field in REQUIRED_FIELDS:
                        if field not in record:
                            errors.append(
                                f"{rel.as_posix()}:{lineno}: missing field {field!r}"
                            )
        except OSError as exc:
            errors.append(f"{rel.as_posix()}: cannot read ({exc})")
    return errors
