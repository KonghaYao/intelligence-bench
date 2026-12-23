"""SQLite streaming data access for exportguard."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class DatabaseError(ValueError):
    pass


def safe_identifier(name: str) -> str:
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise DatabaseError(f"invalid SQL identifier: {name!r}")
    return name


def connect(db_path: str) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.is_file():
        raise DatabaseError(f"database not found: {db_path}")
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def fetch_all(conn: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    table_sql = safe_identifier(table)
    return conn.execute(f'SELECT * FROM "{table_sql}"').fetchall()


def iter_rows(conn: sqlite3.Connection, table: str, source_columns: list[str], primary_key: str):
    table_sql = safe_identifier(table)
    pk_sql = safe_identifier(primary_key)
    cols = []
    for col in source_columns:
        col_sql = safe_identifier(col)
        if col_sql not in cols:
            cols.append(col_sql)
    if pk_sql not in cols:
        cols.append(pk_sql)
    select_list = ", ".join(f'"{col}"' for col in cols)
    sql = f'SELECT {select_list} FROM "{table_sql}" ORDER BY "{pk_sql}" ASC'
    cursor = conn.execute(sql)
    for row in cursor:
        yield row
