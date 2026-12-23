"""Deterministic manifest building and atomic writing for exportguard."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def build_manifest(
    profile: dict,
    fmt: str,
    row_count: int,
    file_sha256: str,
    policy_version: str,
    redaction_rules: list[str],
    retention_days: int,
) -> dict:
    return {
        "schema_version": "exportguard-manifest/1",
        "profile": str(profile.get("profile", "")),
        "format": fmt,
        "policy_version": str(policy_version),
        "row_count": int(row_count),
        "file_sha256": str(file_sha256),
        "redaction_rules": sorted(str(rule) for rule in redaction_rules),
        "retention_days": int(retention_days),
    }


def render_manifest(manifest: dict) -> str:
    return json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def write_manifest_atomic(path: str, manifest: dict) -> None:
    target = Path(path)
    parent = target.parent if str(target.parent) != "." else Path(".")
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(render_manifest(manifest))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(target))
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
