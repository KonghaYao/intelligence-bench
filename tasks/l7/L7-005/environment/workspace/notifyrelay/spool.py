"""Spool reader for notifyrelay."""

from __future__ import annotations

import json
from pathlib import Path


class SpoolError(ValueError):
    pass


def iter_spool_events(spool_path: str):
    """Yield (event, source_label) from a JSONL file or directory of JSONL files."""
    path = Path(spool_path)
    if path.is_file():
        files = [path]
    elif path.is_dir():
        files = sorted(p for p in path.iterdir() if p.is_file() and p.suffix == ".jsonl")
    else:
        raise SpoolError(f"spool path not found: {spool_path}")
    for file_path in files:
        text = file_path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                event = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise SpoolError(f"{file_path}:{lineno}: invalid JSON: {exc}") from exc
            yield event, f"{file_path}:{lineno}"
