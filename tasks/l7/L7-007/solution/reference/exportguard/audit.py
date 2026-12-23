"""Minimal audit log writer for exportguard (metadata only)."""

from __future__ import annotations

import json
import time
from pathlib import Path

SCALAR_TYPES = (str, int, float, bool, type(None))


class AuditWriter:
    def __init__(self, path: str | None):
        self.path = Path(path) if path else None
        if self.path is not None:
            if self.path.parent and str(self.path.parent) != ".":
                self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, event: str, **fields) -> None:
        if self.path is None:
            return
        record = {"event": event, "ts": time.time()}
        for key, value in fields.items():
            if not isinstance(value, SCALAR_TYPES):
                continue
            if isinstance(value, str) and len(value) > 200:
                value = value[:200]
            record[key] = value
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            fh.flush()
