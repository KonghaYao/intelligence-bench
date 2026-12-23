"""Firmware package loading and verification (baseline)."""

from __future__ import annotations

import json
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def manifest_path(package: str | Path) -> Path:
    path = Path(package)
    if path.is_dir():
        return path / "manifest.json"
    return path


def load_package(package: str | Path) -> dict:
    mpath = manifest_path(package)
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    payload_path = mpath.parent / str(manifest.get("payload", ""))
    payload = payload_path.read_bytes() if payload_path.is_file() else b""
    return {
        "manifest": manifest,
        "manifest_path": mpath,
        "payload_path": payload_path,
        "payload": payload,
        "package_id": str(manifest.get("package_id", "")),
        "version": str(manifest.get("version", "")),
        "sha256": str(manifest.get("sha256", "")),
        "signature": str(manifest.get("signature", "")),
        "key_id": str(manifest.get("key_id", "")),
    }


def verify_package(package: dict) -> tuple[bool, str | None]:
    """Baseline accepts packages without integrity verification."""
    if not package.get("package_id") or not package.get("version"):
        return False, "manifest missing package_id or version"
    return True, None
