"""Manifest building for exportguard (pilot implementation)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path


def build_manifest(profile_name: str, fmt: str, row_count: int, file_sha256: str) -> dict:
    return {
        "profile": profile_name,
        "format": fmt,
        "rows": row_count,
        "sha256": file_sha256,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def write_manifest(path: str, manifest: dict) -> None:
    target = Path(path)
    if target.parent and str(target.parent) != ".":
        target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
