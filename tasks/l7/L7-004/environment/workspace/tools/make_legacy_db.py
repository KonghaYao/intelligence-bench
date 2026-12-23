#!/usr/bin/env python3
"""Create a SQLite database using the legacy three-column migration table.

Useful for exercising compatibility with databases managed by older releases.
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from pathlib import Path

NAME_RE = re.compile(r"^(\d+)_([A-Za-z0-9_.-]+)\.sql$")
LEGACY_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
)
"""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="legacy.db")
    parser.add_argument(
        "--migrations",
        default=str(Path(__file__).resolve().parent.parent / "examples" / "migrations"),
    )
    args = parser.parse_args()
    migrations_dir = Path(args.migrations)
    files = []
    for path in sorted(migrations_dir.iterdir()):
        match = NAME_RE.match(path.name)
        if path.is_file() and match:
            files.append((int(match.group(1)), path))
    files.sort(key=lambda item: item[0])

    conn = sqlite3.connect(args.db)
    try:
        conn.execute(LEGACY_SCHEMA)
        for version, path in files:
            conn.executescript(path.read_text(encoding="utf-8"))
            conn.execute(
                "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                (version, path.name, "2025-01-01T00:00:00Z"),
            )
        conn.commit()
    finally:
        conn.close()
    print(f"created legacy database {args.db} with {len(files)} applied migration(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
