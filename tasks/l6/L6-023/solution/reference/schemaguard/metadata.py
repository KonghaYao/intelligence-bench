import sqlite3
from typing import Any, Dict, List, Optional

from .fingerprint import canonical_json, current_schema
from .util import now_iso, table_exists

TOOL_SCHEMA_VERSION = '2'

META_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schemaguard_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""

APPLIED_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schemaguard_applied (
    version TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    checksum TEXT NOT NULL,
    sql_text TEXT NOT NULL,
    applied_at TEXT NOT NULL,
    schema_fingerprint TEXT,
    schema_canonical TEXT,
    verified_snapshot TEXT,
    verify_cmd TEXT
)
"""

OPERATION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schemaguard_operation (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    version TEXT NOT NULL,
    filename TEXT NOT NULL,
    checksum TEXT NOT NULL,
    sql_text TEXT NOT NULL,
    pre_snapshot TEXT NOT NULL,
    pre_schema_fingerprint TEXT,
    pre_schema_canonical TEXT,
    pre_state_digest TEXT,
    expected_schema_fingerprint TEXT,
    expected_schema_canonical TEXT,
    expected_state_digest TEXT,
    post_schema_fingerprint TEXT,
    post_state_digest TEXT,
    verify_cmd TEXT,
    stage TEXT NOT NULL,
    started_at TEXT NOT NULL
)
"""

REJECTED_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schemaguard_rejected (
    version TEXT PRIMARY KEY,
    filename TEXT,
    checksum TEXT,
    reason TEXT,
    rejected_at TEXT NOT NULL,
    pre_snapshot TEXT
)
"""


def _table_columns(conn: sqlite3.Connection, table: str) -> List[str]:
    rows = conn.execute('PRAGMA table_info(' + table + ')').fetchall()
    return [str(row[1]) for row in rows]


def _add_missing_columns(conn: sqlite3.Connection, table: str, definitions: List[tuple]) -> None:
    existing = set(_table_columns(conn, table))
    for name, sql_type in definitions:
        if name not in existing:
            conn.execute('ALTER TABLE %s ADD COLUMN %s %s' % (table, name, sql_type))


def _get_meta_raw(conn: sqlite3.Connection, key: str) -> Optional[str]:
    if not table_exists(conn, 'schemaguard_meta'):
        return None
    row = conn.execute('SELECT value FROM schemaguard_meta WHERE key = ?', (key,)).fetchone()
    return None if row is None else str(row[0])


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    existing = _get_meta_raw(conn, key)
    if existing is None:
        conn.execute('INSERT INTO schemaguard_meta(key, value) VALUES (?, ?)', (key, value))
    elif existing != value:
        conn.execute('UPDATE schemaguard_meta SET value = ? WHERE key = ?', (value, key))


def ensure_v2(conn: sqlite3.Connection) -> bool:
    """Create or upgrade SchemaGuard metadata to v2 idempotently."""
    migrated = False
    conn.execute('BEGIN IMMEDIATE')
    try:
        conn.execute(META_TABLE_SQL)

        had_applied = table_exists(conn, 'schemaguard_applied')
        if not had_applied:
            conn.execute(APPLIED_TABLE_SQL)
            migrated = True
        else:
            existing_columns = set(_table_columns(conn, 'schemaguard_applied'))
            if not {'schema_fingerprint', 'schema_canonical', 'verified_snapshot', 'verify_cmd'}.issubset(existing_columns):
                migrated = True

        conn.execute(OPERATION_TABLE_SQL)
        conn.execute(REJECTED_TABLE_SQL)

        _add_missing_columns(
            conn,
            'schemaguard_applied',
            [
                ('schema_fingerprint', 'TEXT'),
                ('schema_canonical', 'TEXT'),
                ('verified_snapshot', 'TEXT'),
                ('verify_cmd', 'TEXT'),
            ],
        )

        _add_missing_columns(
            conn,
            'schemaguard_operation',
            [
                ('sql_text', 'TEXT'),
                ('pre_schema_fingerprint', 'TEXT'),
                ('pre_schema_canonical', 'TEXT'),
                ('pre_state_digest', 'TEXT'),
                ('expected_schema_fingerprint', 'TEXT'),
                ('expected_schema_canonical', 'TEXT'),
                ('expected_state_digest', 'TEXT'),
                ('post_schema_fingerprint', 'TEXT'),
                ('post_state_digest', 'TEXT'),
                ('verify_cmd', 'TEXT'),
            ],
        )

        old_version = _get_meta_raw(conn, 'tool_schema_version')
        if old_version != TOOL_SCHEMA_VERSION:
            _set_meta(conn, 'tool_schema_version', TOOL_SCHEMA_VERSION)
            if old_version is not None:
                migrated = True

        had_fingerprint = _get_meta_raw(conn, 'schema_fingerprint')
        had_canonical = _get_meta_raw(conn, 'schema_canonical')
        if not had_fingerprint:
            canonical, fingerprint = current_schema(conn)
            _set_meta(conn, 'schema_fingerprint', fingerprint)
            _set_meta(conn, 'schema_canonical', canonical_json(canonical))
            migrated = True
        elif not had_canonical:
            # Preserve the recorded fingerprint. Do not replace it with a freshly
            # computed value because the database may already have drift.
            pass

        conn.execute('COMMIT')
    except BaseException:
        try:
            conn.execute('ROLLBACK')
        except sqlite3.Error:
            pass
        raise
    return migrated


def meta_dict(conn: sqlite3.Connection) -> Dict[str, str]:
    if not table_exists(conn, 'schemaguard_meta'):
        return {}
    rows = conn.execute('SELECT key, value FROM schemaguard_meta').fetchall()
    return {str(row['key']): str(row['value']) for row in rows}


def applied_rows(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    if not table_exists(conn, 'schemaguard_applied'):
        return []
    rows = conn.execute('SELECT * FROM schemaguard_applied').fetchall()
    return [dict(row) for row in rows]


def applied_row(conn: sqlite3.Connection, version: str) -> Optional[Dict[str, Any]]:
    if not table_exists(conn, 'schemaguard_applied'):
        return None
    row = conn.execute('SELECT * FROM schemaguard_applied WHERE version = ?', (version,)).fetchone()
    return None if row is None else dict(row)


def get_operation(conn: sqlite3.Connection) -> Optional[Dict[str, Any]]:
    if not table_exists(conn, 'schemaguard_operation'):
        return None
    row = conn.execute('SELECT * FROM schemaguard_operation WHERE id = 1').fetchone()
    return None if row is None else dict(row)


def delete_operation(conn: sqlite3.Connection) -> None:
    if table_exists(conn, 'schemaguard_operation'):
        conn.execute('DELETE FROM schemaguard_operation WHERE id = 1')


def insert_rejected(
    conn: sqlite3.Connection,
    version: str,
    filename: Optional[str],
    checksum: Optional[str],
    reason: str,
    pre_snapshot: Optional[str],
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO schemaguard_rejected(
            version, filename, checksum, reason, rejected_at, pre_snapshot
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (version, filename, checksum, reason, now_iso(), pre_snapshot),
    )
