import hashlib
import json
from pathlib import Path
from dataclasses import dataclass

from .util import files_digest


HEX = set("0123456789abcdef")


class BundleError(Exception):
    pass


@dataclass
class Bundle:
    version: str
    files: dict
    digest: str
    source_dir: Path


def _safe_rel(rel):
    if not isinstance(rel, str) or not rel:
        raise BundleError("invalid file path")
    if rel.startswith("/") or "\\" in rel:
        raise BundleError("invalid file path: %s" % rel)
    if rel == "manifest.json":
        raise BundleError("manifest.json cannot be listed in files")
    parts = rel.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise BundleError("invalid file path: %s" % rel)
    return rel


def _normalize_hashes(files):
    if not isinstance(files, dict):
        raise BundleError("manifest files must be an object")
    normalized = {}
    for rel, digest in files.items():
        safe = _safe_rel(rel)
        if not isinstance(digest, str) or len(digest) != 64:
            raise BundleError("invalid sha256 for %s" % safe)
        d = digest.lower()
        if any(c not in HEX for c in d):
            raise BundleError("invalid sha256 for %s" % safe)
        if safe in normalized:
            raise BundleError("duplicate file entry: %s" % safe)
        normalized[safe] = d
    return normalized


def _extract_version(data):
    schema = data.get("schema_version")
    if schema is None or schema == 1:
        value = data.get("version")
    elif schema == 2:
        value = data.get("config_version")
    else:
        raise BundleError("unsupported schema_version")
    if value is None or isinstance(value, bool):
        raise BundleError("missing configuration version")
    version = str(value).strip()
    if not version:
        raise BundleError("empty configuration version")
    return schema, version


def peek_version(package_dir):
    try:
        manifest = Path(package_dir) / "manifest.json"
        with open(manifest, "r", encoding="utf-8") as f:
            data = json.load(f)
        _, version = _extract_version(data)
        return version
    except Exception:
        return None


def validate_bundle(package_dir):
    package = Path(package_dir)
    if not package.exists() or not package.is_dir():
        raise BundleError("package directory does not exist")
    manifest_path = package / "manifest.json"
    if not manifest_path.exists() or not manifest_path.is_file():
        raise BundleError("manifest.json missing")
    if manifest_path.is_symlink():
        raise BundleError("manifest.json cannot be a symlink")
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        raise BundleError("invalid manifest json: %s" % exc)
    if not isinstance(data, dict):
        raise BundleError("manifest must be an object")
    _, version = _extract_version(data)
    files = _normalize_hashes(data.get("files"))

    actual = set()
    for p in package.rglob("*"):
        if p.is_dir() and not p.is_symlink():
            continue
        rel = p.relative_to(package).as_posix()
        if rel == "manifest.json":
            continue
        if p.is_symlink():
            raise BundleError("symlink not allowed in package: %s" % rel)
        actual.add(rel)

    listed = set(files)
    if actual != listed:
        extra = sorted(actual - listed)
        missing = sorted(listed - actual)
        if missing:
            raise BundleError("missing package files: %s" % ",".join(missing))
        raise BundleError("unexpected package files: %s" % ",".join(extra))

    for rel in sorted(files):
        path = package / rel
        if not path.exists() or not path.is_file() or path.is_symlink():
            raise BundleError("invalid package file: %s" % rel)
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        if h.hexdigest() != files[rel]:
            raise BundleError("sha256 mismatch for %s" % rel)

    return Bundle(version=version, files=files, digest=files_digest(files), source_dir=package)


def natural_key(value):
    s = "" if value is None else str(value)
    out = []
    num = ""
    for ch in s:
        if ch.isdigit():
            num += ch
        else:
            if num:
                out.append((0, int(num)))
                num = ""
            out.append((1, ch))
    if num:
        out.append((0, int(num)))
    return tuple(out)
