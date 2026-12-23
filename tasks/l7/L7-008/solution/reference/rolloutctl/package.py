"""Firmware package loading and verification (reference)."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


class PackageRejected(RuntimeError):
    """Raised when a package fails integrity or signature verification."""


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


def _trusted_keys() -> dict:
    path = REPO_ROOT / "policies" / "trusted_keys.json"
    return json.loads(path.read_text(encoding="utf-8"))


def verify_package(package: dict) -> tuple[bool, str | None]:
    """Verify payload SHA-256 and HMAC-SHA256 manifest signature."""
    manifest = package.get("manifest") or {}
    required = ("package_id", "version", "payload", "sha256", "signature", "key_id")
    for key in required:
        if not str(manifest.get(key, "")).strip():
            return False, f"manifest missing field: {key}"
    payload_path = package.get("payload_path")
    if payload_path is None or not Path(payload_path).is_file():
        return False, "payload file missing"
    actual_sha = hashlib.sha256(Path(payload_path).read_bytes()).hexdigest()
    if not hmac.compare_digest(actual_sha, package["sha256"]):
        return False, "payload sha256 mismatch"
    keys = _trusted_keys()
    key = keys.get(package["key_id"])
    if not key:
        return False, f"unknown key_id: {package['key_id']}"
    message = f"{package['package_id']}:{package['version']}:{package['sha256']}"
    expected = hmac.new(key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, package["signature"]):
        return False, "invalid signature"
    return True, None
