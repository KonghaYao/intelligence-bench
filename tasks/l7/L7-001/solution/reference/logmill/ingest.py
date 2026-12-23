"""Ingest JSONL logs into hourly archive files.

The implementation merges input records with existing archive contents, writes
canonical sorted/deduplicated hourly files atomically, and quarantines invalid
lines without aborting the batch.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path


class IngestError(Exception):
    """Raised when the input layout cannot be processed."""


REQUIRED_FIELDS = ("timestamp", "level", "message")
QUARANTINE_DIR = "_quarantine"
HOUR_FILE_RE = re.compile(r"^\d{2}\.jsonl$")


def discover_input_files(input_root: Path) -> list[tuple[str, Path]]:
    if not input_root.is_dir():
        raise IngestError(f"input directory not found: {input_root}")
    files: list[tuple[str, Path]] = []
    for service_dir in sorted(p for p in input_root.iterdir() if p.is_dir()):
        for path in sorted(service_dir.rglob("*.jsonl")):
            if path.is_file():
                files.append((service_dir.name, path))
    return files


def parse_timestamp_utc(timestamp: str) -> datetime:
    if not isinstance(timestamp, str):
        raise ValueError("timestamp must be a string")
    text = timestamp.strip()
    if not text:
        raise ValueError("empty timestamp")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include a timezone offset")
    return parsed.astimezone(timezone.utc)


def canonical_json(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _validate_record(record: object) -> datetime:
    if not isinstance(record, dict):
        raise ValueError("record must be a JSON object")
    for field in REQUIRED_FIELDS:
        if field not in record:
            raise ValueError(f"missing field {field!r}")
    if not isinstance(record["timestamp"], str):
        raise ValueError("timestamp must be a string")
    if not isinstance(record["level"], str):
        raise ValueError("level must be a string")
    if not isinstance(record["message"], str):
        raise ValueError("message must be a string")
    return parse_timestamp_utc(record["timestamp"])


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _load_existing(
    archive_root: Path,
) -> tuple[dict[tuple[str, str, str], set[str]], dict[str, set[tuple[str, int, str]]]]:
    buckets: dict[tuple[str, str, str], set[str]] = {}
    quarantine: dict[str, set[tuple[str, int, str]]] = {}
    if not archive_root.is_dir():
        return buckets, quarantine
    for path in sorted(archive_root.rglob("*.jsonl")):
        if not path.is_file():
            continue
        rel = path.relative_to(archive_root)
        parts = rel.parts
        if not parts:
            continue
        if parts[0] == QUARANTINE_DIR:
            if len(parts) != 2:
                continue
            service = path.name[: -len(".jsonl")]
            entries = quarantine.setdefault(service, set())
            try:
                text = _read_text(path)
            except OSError:
                continue
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    entry = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                source = entry.get("source")
                number = entry.get("line")
                raw = entry.get("raw")
                if isinstance(source, str) and isinstance(number, int) and isinstance(raw, str):
                    entries.add((source, number, raw))
            continue
        if len(parts) != 3 or not HOUR_FILE_RE.match(parts[2]):
            continue
        service, date_part, hour_file = parts
        hour = hour_file[: -len(".jsonl")]
        key = (service, date_part, hour)
        records = buckets.setdefault(key, set())
        try:
            text = _read_text(path)
        except OSError:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except ValueError:
                # Ignore a truncated/partial line left by an interrupted writer;
                # the next deterministic rewrite replaces the file atomically.
                continue
            if isinstance(record, dict):
                records.add(canonical_json(record))
    return buckets, quarantine


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        try:
            if path.read_text(encoding="utf-8") == content:
                return
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp_name, str(path))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def ingest(input_root: Path, archive_root: Path) -> int:
    files = discover_input_files(input_root)
    archive_root = Path(archive_root)
    archive_root.mkdir(parents=True, exist_ok=True)
    buckets, quarantine = _load_existing(archive_root)

    count = 0
    for service, path in files:
        relative = path.relative_to(input_root).as_posix()
        try:
            content = _read_text(path)
        except (OSError, UnicodeDecodeError) as exc:
            raise IngestError(f"cannot read input file {relative}: {exc}") from exc
        for lineno, line in enumerate(content.splitlines(), start=1):
            text = line.rstrip("\r")
            if not text.strip():
                continue
            try:
                record = json.loads(text)
                moment = _validate_record(record)
            except (ValueError, TypeError) as exc:
                quarantine.setdefault(service, set()).add((relative, lineno, text))
                continue
            date_part = moment.strftime("%Y-%m-%d")
            hour_part = moment.strftime("%H")
            key = (service, date_part, hour_part)
            buckets.setdefault(key, set()).add(canonical_json(record))
            count += 1

    for (service, date_part, hour_part), records in sorted(buckets.items()):
        content = "".join(line + "\n" for line in sorted(records))
        target = archive_root / service / date_part / f"{hour_part}.jsonl"
        _write_atomic(target, content)

    for service, entries in sorted(quarantine.items()):
        if not entries:
            continue
        lines = []
        for source, number, raw in sorted(entries, key=lambda item: (item[0], item[1], item[2])):
            lines.append(
                canonical_json({"source": source, "line": number, "raw": raw})
            )
        content = "".join(line + "\n" for line in lines)
        target = archive_root / QUARANTINE_DIR / f"{service}.jsonl"
        _write_atomic(target, content)

    return count
