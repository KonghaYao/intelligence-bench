import hashlib
import json
import re
import sqlite3
from typing import Any, Dict, List, Tuple

from .util import json_compact, sha256_text

METADATA_PREFIX = 'schemaguard_'


def normalize_sql(sql: str) -> str:
    value = sql or ''
    value = re.sub(r'/\*.*?\*/', ' ', value, flags=re.S)
    value = re.sub(r'--[^\n\r]*', ' ', value)
    value = ' '.join(value.split())
    value = value.strip().rstrip(';')
    value = re.sub(r'\s*([(),;])\s*', r'\1', value)
    value = re.sub(r'\s+', ' ', value)
    return value.lower()


def current_schema(conn: sqlite3.Connection) -> Tuple[List[Dict[str, str]], str]:
    rows = conn.execute(
        """
        SELECT type, name, tbl_name, sql
        FROM sqlite_master
        WHERE type IN ('table', 'index', 'trigger', 'view')
          AND sql IS NOT NULL
          AND name NOT LIKE 'sqlite_%'
          AND name NOT LIKE 'schemaguard_%'
          AND tbl_name NOT LIKE 'schemaguard_%'
        """
    ).fetchall()

    canonical: List[Dict[str, str]] = []
    for row in rows:
        canonical.append(
            {
                'type': str(row['type']),
                'name': str(row['name']),
                'tbl_name': str(row['tbl_name']),
                'sql': normalize_sql(str(row['sql'])),
            }
        )
    canonical.sort(key=lambda item: (item['type'], item['name']))
    serialized = json_compact(canonical)
    return canonical, hashlib.sha256(serialized.encode('utf-8')).hexdigest()


def schema_diff(expected: List[Dict[str, str]], actual: List[Dict[str, str]]) -> List[Dict[str, Any]]:
    expected_map = {(item.get('type'), item.get('name')): item for item in expected}
    actual_map = {(item.get('type'), item.get('name')): item for item in actual}
    differences: List[Dict[str, Any]] = []

    for key in sorted(set(expected_map) | set(actual_map)):
        left = expected_map.get(key)
        right = actual_map.get(key)
        if left is None and right is not None:
            differences.append(
                {
                    'change': 'added',
                    'type': right.get('type'),
                    'name': right.get('name'),
                    'actual_sql': right.get('sql'),
                }
            )
        elif left is not None and right is None:
            differences.append(
                {
                    'change': 'removed',
                    'type': left.get('type'),
                    'name': left.get('name'),
                    'expected_sql': left.get('sql'),
                }
            )
        elif left is not None and right is not None and left.get('sql') != right.get('sql'):
            differences.append(
                {
                    'change': 'changed',
                    'type': right.get('type'),
                    'name': right.get('name'),
                    'expected_sql': left.get('sql'),
                    'actual_sql': right.get('sql'),
                }
            )
    return differences


def _value_bytes(value: Any) -> bytes:
    if value is None:
        return b'N'
    if isinstance(value, bytes):
        return b'B' + str(len(value)).encode('ascii') + b':' + value.hex().encode('ascii')
    if isinstance(value, bool):
        return b'I1' if value else b'I0'
    if isinstance(value, int):
        raw = str(value).encode('ascii')
        return b'I' + str(len(raw)).encode('ascii') + b':' + raw
    if isinstance(value, float):
        raw = repr(value).encode('ascii')
        return b'F' + str(len(raw)).encode('ascii') + b':' + raw
    if isinstance(value, str):
        raw = value.encode('utf-8')
        return b'S' + str(len(raw)).encode('ascii') + b':' + raw
    raw = repr(value).encode('utf-8')
    return b'X' + str(len(raw)).encode('ascii') + b':' + raw


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def logical_data_digest(conn: sqlite3.Connection) -> str:
    tables = conn.execute(
        """
        SELECT name
        FROM sqlite_master
        WHERE type = 'table'
          AND name NOT LIKE 'sqlite_%'
          AND name NOT LIKE 'schemaguard_%'
        ORDER BY name
        """
    ).fetchall()

    digest = hashlib.sha256()
    for table_row in tables:
        table_name = str(table_row['name'])
        digest.update(b'TABLE')
        digest.update(_value_bytes(table_name))

        quoted = _quote_identifier(table_name)
        try:
            rows = conn.execute('SELECT * FROM ' + quoted).fetchall()
        except sqlite3.Error:
            digest.update(b'UNREADABLE')
            continue

        encoded_rows: List[bytes] = []
        for row in rows:
            pieces = [_value_bytes(value) for value in tuple(row)]
            encoded_rows.append(b'|'.join(pieces))
        encoded_rows.sort()
        for encoded in encoded_rows:
            digest.update(b'ROW')
            digest.update(str(len(encoded)).encode('ascii'))
            digest.update(b':')
            digest.update(encoded)
    return digest.hexdigest()


def application_state(conn: sqlite3.Connection) -> Dict[str, Any]:
    canonical, schema_fingerprint = current_schema(conn)
    data_digest = logical_data_digest(conn)
    state_material = (schema_fingerprint + '|' + data_digest).encode('ascii')
    state_digest = hashlib.sha256(state_material).hexdigest()
    return {
        'canonical': canonical,
        'schema_fingerprint': schema_fingerprint,
        'data_digest': data_digest,
        'state_digest': state_digest,
    }


def canonical_json(canonical: List[Dict[str, str]]) -> str:
    return json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def parse_canonical(value: Any) -> List[Dict[str, str]]:
    if not value:
        return []
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(str(value))
    except (ValueError, TypeError):
        return []
    return parsed if isinstance(parsed, list) else []
