"""Ingest JSONL logs into hourly archive files."""

from __future__ import annotations

import json
from pathlib import Path


class IngestError(Exception):
    """Raised when the input layout cannot be processed."""


REQUIRED_FIELDS = ("timestamp", "level", "message")


def discover_input_files(input_root: Path) -> list[tuple[str, Path]]:
    if not input_root.is_dir():
        raise IngestError(f"input directory not found: {input_root}")
    files: list[tuple[str, Path]] = []
    for service_dir in sorted(p for p in input_root.iterdir() if p.is_dir()):
        for path in sorted(service_dir.rglob("*.jsonl")):
            if path.is_file():
                files.append((service_dir.name, path))
    return files


def timestamp_bucket(timestamp: str) -> tuple[str, str]:
    """Return (YYYY-MM-DD, HH) for an input timestamp."""
    if len(timestamp) < 13 or timestamp[10] != "T":
        raise ValueError(f"invalid timestamp: {timestamp!r}")
    return timestamp[:10], timestamp[11:13]


def canonical_json(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def ingest(input_root: Path, archive_root: Path) -> int:
    files = discover_input_files(input_root)
    archive_root.mkdir(parents=True, exist_ok=True)
    count = 0
    for service, path in files:
        relative = path.relative_to(input_root).as_posix()
        with path.open("r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, start=1):
                text = line.rstrip("\n")
                if not text.strip():
                    continue
                record = json.loads(text)
                for field in REQUIRED_FIELDS:
                    if field not in record:
                        raise KeyError(f"{relative}:{lineno}: missing field {field!r}")
                timestamp = record["timestamp"]
                if not isinstance(timestamp, str):
                    raise ValueError(f"{relative}:{lineno}: timestamp must be a string")
                date_part, hour_part = timestamp_bucket(timestamp)
                target = archive_root / service / date_part / f"{hour_part}.jsonl"
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("a", encoding="utf-8") as out:
                    out.write(canonical_json(record) + "\n")
                count += 1
    return count
