#!/usr/bin/env python3
"""Check an exportguard output file against its manifest and source database."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path


def sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate export file, manifest and row count")
    parser.add_argument("--db", required=True)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--profiles-dir", default="profiles")
    parser.add_argument("--out", required=True)
    parser.add_argument("--manifest", required=True)
    args = parser.parse_args()

    profiles_dir = Path(args.profiles_dir)
    profile_path = profiles_dir / f"{args.profile}.json"
    if not profile_path.is_file() and (profiles_dir / args.profile).is_file():
        profile_path = profiles_dir / args.profile
    if not profile_path.is_file():
        print(json.dumps({"ok": False, "error": f"profile not found: {args.profile}"}))
        return 2
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    out_path = Path(args.out)
    manifest_path = Path(args.manifest)
    if not out_path.is_file() or not manifest_path.is_file():
        print(json.dumps({"ok": False, "error": "output or manifest missing"}))
        return 1
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    conn = sqlite3.connect(args.db)
    try:
        db_rows = conn.execute(f'SELECT COUNT(*) FROM "{profile["table"]}"').fetchone()[0]
    finally:
        conn.close()
    actual_hash = sha256_file(out_path)
    manifest_hash = manifest.get("file_sha256") or manifest.get("sha256")
    manifest_rows = manifest.get("row_count", manifest.get("rows"))
    result = {
        "ok": manifest_hash == actual_hash and manifest_rows == db_rows,
        "db_rows": db_rows,
        "manifest_rows": manifest_rows,
        "actual_sha256": actual_hash,
        "manifest_sha256": manifest_hash,
        "hash_match": manifest_hash == actual_hash,
        "rows_match": manifest_rows == db_rows,
    }
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
