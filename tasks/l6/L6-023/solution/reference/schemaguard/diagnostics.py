import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from .fingerprint import current_schema, parse_canonical, schema_diff
from .lock import read_lock_status
from .metadata import applied_rows, get_operation, meta_dict
from .migrations import scan_migrations, version_key
from .util import connect_db, lock_path, sha256_bytes, table_exists


def _archived_bytes(row: Dict[str, Any]) -> bytes:
    value = row.get('sql_text')
    if value is None:
        return b''
    if isinstance(value, bytes):
        return value
    return str(value).encode('utf-8')


def _operation_summary(op: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if op is None:
        return None
    return {
        'version': op.get('version'),
        'filename': op.get('filename'),
        'checksum': op.get('checksum'),
        'stage': op.get('stage'),
        'started_at': op.get('started_at'),
        'pre_snapshot': op.get('pre_snapshot'),
    }


def build_report(
    db_path: str,
    migrations_dir: str,
    ignore_lock: bool = False,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    report: Dict[str, Any] = {
        'ok': False,
        'db': str(db_path),
        'migrations_dir': str(migrations_dir),
        'metadata_version': None,
        'applied_versions': [],
        'pending_versions': [],
        'checksum_drift': [],
        'schema_drift': {
            'detected': False,
            'expected_fingerprint': None,
            'actual_fingerprint': None,
            'differences': [],
        },
        'unfinished': None,
        'lock': {},
        'errors': [],
    }

    migrations, migration_errors = scan_migrations(migrations_dir)
    report['errors'].extend(migration_errors)

    if not Path(db_path).exists():
        report['errors'].append('database does not exist: ' + str(db_path))
        report['lock'] = read_lock_status(lock_path(db_path))
        return report

    owns_conn = conn is None
    if conn is None:
        conn = connect_db(db_path)

    try:
        meta = meta_dict(conn)
        report['metadata_version'] = meta.get('tool_schema_version')
        if not meta:
            report['errors'].append('SchemaGuard metadata is missing')
        elif meta.get('tool_schema_version') != '2':
            report['errors'].append('unsupported metadata version: ' + str(meta.get('tool_schema_version')))

        applied = applied_rows(conn)
        applied_sorted = sorted(applied, key=lambda row: version_key(row.get('version', '')))
        report['applied_versions'] = [str(row.get('version')) for row in applied_sorted]
        applied_keys = {version_key(str(row.get('version'))) for row in applied_sorted}

        migration_map = {version_key(mig.version): mig for mig in migrations}
        pending = [mig for mig in migrations if version_key(mig.version) not in applied_keys]
        report['pending_versions'] = [mig.version for mig in pending]

        if applied_sorted and pending:
            max_applied = max(version_key(str(row.get('version'))) for row in applied_sorted)
            for mig in pending:
                if mig.numeric_version < max_applied:
                    report['errors'].append(
                        'pending migration version %s is lower than an applied version' % mig.version
                    )

        checksum_drift: List[Dict[str, Any]] = []
        for row in applied_sorted:
            version = str(row.get('version'))
            expected = str(row.get('checksum'))
            archive_digest = sha256_bytes(_archived_bytes(row))
            if archive_digest != expected:
                checksum_drift.append(
                    {
                        'version': version,
                        'expected': expected,
                        'actual': archive_digest,
                        'source': 'archive',
                        'reason': 'archived SQL digest differs from recorded checksum',
                    }
                )

            migration = migration_map.get(version_key(version))
            if migration is None:
                checksum_drift.append(
                    {
                        'version': version,
                        'expected': expected,
                        'actual': None,
                        'source': 'file',
                        'reason': 'migration file is missing',
                    }
                )
            elif migration.checksum != expected:
                checksum_drift.append(
                    {
                        'version': version,
                        'expected': expected,
                        'actual': migration.checksum,
                        'source': 'file',
                        'reason': 'migration file digest differs from recorded checksum',
                    }
                )
        report['checksum_drift'] = checksum_drift

        actual_canonical, actual_fingerprint = current_schema(conn)
        expected_fingerprint = meta.get('schema_fingerprint')
        if not expected_fingerprint and applied_sorted:
            for row in reversed(applied_sorted):
                if row.get('schema_fingerprint'):
                    expected_fingerprint = str(row.get('schema_fingerprint'))
                    if not meta.get('schema_canonical') and row.get('schema_canonical'):
                        meta['schema_canonical'] = row.get('schema_canonical')
                    break

        expected_canonical = parse_canonical(meta.get('schema_canonical'))
        schema_drift_obj: Dict[str, Any] = {
            'detected': False,
            'expected_fingerprint': expected_fingerprint,
            'actual_fingerprint': actual_fingerprint,
            'differences': [],
        }
        if expected_fingerprint and expected_fingerprint != actual_fingerprint:
            schema_drift_obj['detected'] = True
            if meta.get('schema_canonical'):
                schema_drift_obj['differences'] = schema_diff(expected_canonical, actual_canonical)
            else:
                schema_drift_obj['differences'] = [
                    {
                        'change': 'fingerprint',
                        'expected_fingerprint': expected_fingerprint,
                        'actual_fingerprint': actual_fingerprint,
                    }
                ]
        report['schema_drift'] = schema_drift_obj

        op = get_operation(conn)
        report['unfinished'] = _operation_summary(op)

    finally:
        if owns_conn:
            conn.close()

    lock_status = read_lock_status(lock_path(db_path))
    report['lock'] = lock_status

    lock_blocks = bool(lock_status.get('exists')) and not ignore_lock
    report['ok'] = (
        len(report['errors']) == 0
        and len(report['checksum_drift']) == 0
        and not report['schema_drift'].get('detected')
        and report['unfinished'] is None
        and not lock_blocks
    )
    return report
