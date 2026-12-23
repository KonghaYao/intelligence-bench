#!/usr/bin/env python3
"""Create a SQLite catalog DB from data/catalog_seed.json."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cache_service.db import create_database_from_seed  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--seed", default=str(ROOT / "data" / "catalog_seed.json"))
    args = parser.parse_args()
    create_database_from_seed(args.db, args.seed)
    print(f"created {args.db}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
