#!/usr/bin/env python3
import argparse
import sqlite3
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description='Create a SchemaGuard v1 metadata fixture database.')
    parser.add_argument('--db', required=True)
    args = parser.parse_args()

    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    sql_path = Path(__file__).with_name('v1_state.sql')
    sql = sql_path.read_text(encoding='utf-8')
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
