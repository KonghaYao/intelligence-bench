#!/usr/bin/env python3
"""Build the deterministic legacy-format database sample in legacy_db/."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from legacy.importer_v1 import import_v1  # noqa: E402


def main() -> int:
    db_path = ROOT / "legacy_db" / "ledger-legacy.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    count = import_v1(ROOT / "batches" / "legacy-batch", db_path)
    print(f"built {db_path} with {count} legacy rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
