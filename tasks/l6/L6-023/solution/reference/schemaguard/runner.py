import json
import os
import re
import shutil
import sqlite3
import subprocess
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .diagnostics import build_report
from .fingerprint import application_state, canonical_json, current_schema, parse_canonical, schema_diff
from .lock import FileLock, LockBusy, read_lock_status
from .metadata import (
    applied_row,
    applied_rows,
    delete_operation,
    ensure_v2,
    get_operation,
    insert_rejected,
)
from .migrations import Migration, scan_migrations, version_key
from .snapshot import (
    cleanup_temps,
    create_snapshot,
    make_evidence_copy,
    restore_from_file,
)
from .util import (
    FaultPoint,
    connect_db,
    json_compact,
    lock_path,
    now_iso,
    now_ns,
    state_dir,
    transaction,
)


_FAULT_ENV = 'SCHEMAGUARD_FAULT'


def _meaningful_sql(text: str) -> bool:
    stripped = re.sub(r'/\*.*?\*/', '', text, flags=re.S)
    stripped = re.sub(r'--[^\n\r]*', '', stripped)
    return bool(stripped.strip())


def iter_sql_statements(script: str) -> Iterable[str]:
    buffer: List[str] = []
    for char in script:
        buffer.append(char)
        if char == ';':
            candidate = ''.join(buffer)
            if sqlite3.complete_statement(candidate):
                if _meaningful_sql(candidate):
                    yield candidate
                buffer = []
    tail = ''.join(buffer)
    if _meaningful_sql(tail):
        yield tail


def execute_sql_transaction(conn: sqlite3.Connection, script: str) -> None:
    conn.execute('BEGIN IMMEDIATE')
    try:
        for statement in iter_sql_statements(script):
            conn.execute(statement)
        conn.execute('COMMIT')
    except BaseException:
        try:
            conn.execute('ROLLBACK')
        except sqlite3.Error:
            pass
        raise


def run_verify_command(cmd: Optional[str], db_path: str) -> Tuple[int, str]:
    if not cmd:
        return 0, ''
    env = dict(os.environ)
    env['SCHEMAGUARD_DB'] = os.path.abspath(db_path)
    try:
        completed = subprocess.run(
            cmd,
            shell=True,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=300,
        )
        return completed.returncode, completed.stdout or ''
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout if isinstance(exc.stdout, str) else ''
        return 124, output + '\nverification command timed out'
    except Exception as exc:
        return 125, 'verification command failed to start: %s' % exc


def _state_from_conn(conn: sqlite3.Connection) -> Dict[str, Any]:
    return application_state(conn)


def _compute_expected_from_snapshot(pre_snapshot: str, sql_text: str) -> Dict[str, Any]:
    tmp_dir = state_dir(pre_snapshot) if False else None
    # The caller passes a snapshot file; derive the state directory from the
    # database path by placing shadow files under the snapshot's sibling tree.
    snapshot_path = Path(pre_snapshot)
    tmp_base = snapshot_path.parent.parent / 'tmp'
    tmp_base.mkdir(parents=True, exist_ok=True)
    shadow = tmp_base / ('shadow-' + uuid.uuid4().hex + '.sqlite3')
    shutil.copy2(snapshot_path, shadow)
    try:
        conn = connect_db(str(shadow))
        try:
            execute_sql_transaction(conn, sql_text)
            return _state_from_conn(conn)
        finally:
            conn.close()
    finally:
        try:
            if shadow.exists():
                shadow.unlink()
        except OSError:
            pass


def _insert_operation(
    conn: sqlite3.Connection,
    migration: Migration,
    pre_snapshot: str,
    pre_state: Dict[str, Any],
    expected: Dict[str, Any],
    verify_cmd: Optional[str],
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO schemaguard_operation(
            id, version, filename, checksum, sql_text, pre_snapshot,
            pre_schema_fingerprint, pre_schema_canonical, pre_state_digest,
            expected_schema_fingerprint, expected_schema_canonical, expected_state_digest,
            post_schema_fingerprint, post_state_digest, verify_cmd, stage, started_at
        ) VALUES (
            1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, 'prepared', ?
        )
        """,
        (
            migration.version,
            migration.filename,
            migration.checksum,
            migration.sql_text or '',
            str(pre_snapshot),
            pre_state.get('schema_fingerprint'),
            canonical_json(pre_state.get('canonical', [])),
            pre_state.get('state_digest'),
            expected.get('schema_fingerprint'),
            canonical_json(expected.get('canonical', [])),
            expected.get('state_digest'),
            verify_cmd,
            now_iso(),
        ),
    )


def _mark_sql_applied(db_path: str) -> None:
    conn = connect_db(db_path)
    try:
        state = _state_from_conn(conn)
        conn.execute(
            """
            UPDATE schemaguard_operation
            SET stage = 'sql_applied',
                post_schema_fingerprint = ?,
                post_state_digest = ?
            WHERE id = 1
            """,
            (state.get('schema_fingerprint'), state.get('state_digest')),
        )
    finally:
        conn.close()


def _write_rollback_evidence(db_path: str, op: Dict[str, Any], failed_copy: str, reason: str) -> str:
    directory = state_dir(db_path) / 'rollbacks'
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / ('rollback-%s-%d.json' % (str(op.get('version', 'unknown')), now_ns()))
    payload = {
        'version': op.get('version'),
        'filename': op.get('filename'),
        'checksum': op.get('checksum'),
        'reason': reason,
        'pre_snapshot': op.get('pre_snapshot'),
        'failed_copy': failed_copy,
        'created_at': now_iso(),
        'rejected': True,
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    return str(target.resolve())


def rollback_operation(db_path: str, op: Dict[str, Any], reason: str) -> Dict[str, Any]:
    version = str(op.get('version', 'unknown'))
    failed_copy = make_evidence_copy(db_path, 'failed', version)
    pre_snapshot = op.get('pre_snapshot')
    if not pre_snapshot:
        raise RuntimeError('operation has no pre-snapshot')
    restore_from_file(str(pre_snapshot), db_path)

    conn = connect_db(db_path)
    try:
        ensure_v2(conn)
        insert_rejected(
            conn,
            version=version,
            filename=op.get('filename'),
            checksum=op.get('checksum'),
            reason=reason,
            pre_snapshot=str(pre_snapshot),
        )
    finally:
        conn.close()

    evidence = _write_rollback_evidence(db_path, op, str(failed_copy), reason)
    return {
        'rejected_version': version,
        'reason': reason,
        'failed_copy': str(failed_copy),
        'pre_snapshot': str(pre_snapshot),
        'evidence': evidence,
    }


def finalize_operation(
    db_path: str,
    op: Dict[str, Any],
    verify_cmd: Optional[str],
) -> Dict[str, Any]:
    version = str(op.get('version'))
    conn = connect_db(db_path)
    try:
        conn.execute('BEGIN IMMEDIATE')
        try:
            existing = applied_row(conn, version)
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO schemaguard_applied(
                        version, filename, checksum, sql_text, applied_at,
                        schema_fingerprint, schema_canonical, verified_snapshot, verify_cmd
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (
                        version,
                        op.get('filename'),
                        op.get('checksum'),
                        op.get('sql_text') or '',
                        now_iso(),
                        op.get('expected_schema_fingerprint'),
                        op.get('expected_schema_canonical'),
                        verify_cmd if verify_cmd is not None else op.get('verify_cmd'),
                    ),
                )
            elif existing.get('checksum') != op.get('checksum'):
                raise RuntimeError('version %s is already applied with a different checksum' % version)

            conn.execute(
                "INSERT OR REPLACE INTO schemaguard_meta(key, value) VALUES ('schema_fingerprint', ?)",
                (op.get('expected_schema_fingerprint'),),
            )
            conn.execute(
                "INSERT OR REPLACE INTO schemaguard_meta(key, value) VALUES ('schema_canonical', ?)",
                (op.get('expected_schema_canonical'),),
            )
            conn.execute("INSERT OR REPLACE INTO schemaguard_meta(key, value) VALUES ('tool_schema_version', '2')")
            delete_operation(conn)
            conn.execute('COMMIT')
        except BaseException:
            try:
                conn.execute('ROLLBACK')
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()

    verified = create_snapshot(db_path, 'verified', version)

    conn = connect_db(db_path)
    try:
        conn.execute(
            'UPDATE schemaguard_applied SET verified_snapshot = ? WHERE version = ?',
            (str(verified), version),
        )
    finally:
        conn.close()

    return {
        'version': version,
        'verified_snapshot': str(verified),
    }


def _check_state_matches(conn: sqlite3.Connection, expected: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    actual = _state_from_conn(conn)
    same = (
        actual.get('state_digest') == expected.get('state_digest')
        and actual.get('schema_fingerprint') == expected.get('schema_fingerprint')
    )
    return same, actual


def apply_one(db_path: str, migration: Migration, verify_cmd: Optional[str]) -> Tuple[int, Dict[str, Any]]:
    if migration.sql_text is None:
        return 1, {'ok': False, 'error': 'migration is not valid UTF-8', 'version': migration.version}

    pre_snapshot = create_snapshot(db_path, 'pre', migration.version)

    conn = connect_db(db_path)
    try:
        pre_state = _state_from_conn(conn)
    finally:
        conn.close()

    try:
        expected = _compute_expected_from_snapshot(str(pre_snapshot), migration.sql_text)
    except Exception as exc:
        conn = connect_db(db_path)
        try:
            ensure_v2(conn)
            insert_rejected(
                conn,
                migration.version,
                migration.filename,
                migration.checksum,
                'migration SQL failed during shadow execution: %s' % exc,
                str(pre_snapshot),
            )
        finally:
            conn.close()
        return 1, {
            'ok': False,
            'version': migration.version,
            'error': 'migration SQL failed during shadow execution: %s' % exc,
            'pre_snapshot': str(pre_snapshot),
        }

    conn = connect_db(db_path)
    try:
        _insert_operation(conn, migration, str(pre_snapshot), pre_state, expected, verify_cmd)
    finally:
        conn.close()

    try:
        conn = connect_db(db_path)
        try:
            execute_sql_transaction(conn, migration.sql_text)
        finally:
            conn.close()
    except Exception as exc:
        op = {
            'version': migration.version,
            'filename': migration.filename,
            'checksum': migration.checksum,
            'pre_snapshot': str(pre_snapshot),
        }
        try:
            rollback_info = rollback_operation(db_path, op, 'migration SQL failed: %s' % exc)
        except Exception as rollback_exc:
            return 1, {'ok': False, 'version': migration.version, 'error': str(exc), 'rollback_error': str(rollback_exc)}
        return 1, {'ok': False, 'version': migration.version, 'error': str(exc), 'rollback': rollback_info}

    if os.environ.get(_FAULT_ENV) == 'after_sql_before_mark':
        raise FaultPoint('fault injected after_sql_before_mark')

    _mark_sql_applied(db_path)

    if os.environ.get(_FAULT_ENV) == 'after_mark_before_verify':
        raise FaultPoint('fault injected after_mark_before_verify')

    rc, output = run_verify_command(verify_cmd, db_path)
    if rc != 0:
        op = {
            'version': migration.version,
            'filename': migration.filename,
            'checksum': migration.checksum,
            'pre_snapshot': str(pre_snapshot),
        }
        rollback_info = rollback_operation(db_path, op, 'verification command exited with %d: %s' % (rc, output[-2000:]))
        return 1, {
            'ok': False,
            'version': migration.version,
            'error': 'verification failed',
            'verify_exit_code': rc,
            'verify_output': output[-2000:],
            'rollback': rollback_info,
        }

    conn = connect_db(db_path)
    try:
        matches, actual = _check_state_matches(conn, expected)
    finally:
        conn.close()

    if not matches:
        op = {
            'version': migration.version,
            'filename': migration.filename,
            'checksum': migration.checksum,
            'pre_snapshot': str(pre_snapshot),
        }
        rollback_info = rollback_operation(db_path, op, 'post-migration logical state differs from expected state')
        return 1, {
            'ok': False,
            'version': migration.version,
            'error': 'post-migration state mismatch',
            'actual_state_digest': actual.get('state_digest'),
            'expected_state_digest': expected.get('state_digest'),
            'rollback': rollback_info,
        }

    conn = connect_db(db_path)
    try:
        op = get_operation(conn)
    finally:
        conn.close()
    if op is None:
        return 1, {'ok': False, 'version': migration.version, 'error': 'operation state disappeared before finalization'}

    finalized = finalize_operation(db_path, op, verify_cmd)
    return 0, {
        'ok': True,
        'version': migration.version,
        'checksum': migration.checksum,
        'schema_fingerprint': expected.get('schema_fingerprint'),
        'verified_snapshot': finalized.get('verified_snapshot'),
    }


def apply_command(
    db_path: str,
    migrations_dir: str,
    verify_cmd: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    lock = FileLock(db_path)
    try:
        lock.acquire()
    except LockBusy as exc:
        return 1, {'ok': False, 'error': str(exc), 'lock': exc.status}

    try:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = connect_db(db_path)
        try:
            ensure_v2(conn)
        finally:
            conn.close()

        before = build_report(db_path, migrations_dir, ignore_lock=True)
        if not before.get('ok'):
            return 1, {
                'ok': False,
                'error': 'preflight check failed',
                'report': before,
            }

        migrations, scan_errors = scan_migrations(migrations_dir)
        if scan_errors:
            return 1, {'ok': False, 'error': 'migration scan failed', 'errors': scan_errors}

        conn = connect_db(db_path)
        try:
            applied = applied_rows(conn)
        finally:
            conn.close()
        applied_keys = {version_key(str(row.get('version'))) for row in applied}
        pending = [mig for mig in migrations if version_key(mig.version) not in applied_keys]

        if not pending:
            return 0, {'ok': True, 'applied_now': [], 'message': 'no pending migrations'}

        applied_now: List[Dict[str, Any]] = []
        for migration in pending:
            code, info = apply_one(db_path, migration, verify_cmd)
            if code != 0:
                return 1, {
                    'ok': False,
                    'failed_version': migration.version,
                    'result': info,
                    'applied_now': applied_now,
                }
            applied_now.append(info)
            conn = connect_db(db_path)
            try:
                row = applied_row(conn, migration.version)
            finally:
                conn.close()
            if row is None:
                return 1, {
                    'ok': False,
                    'error': 'migration did not record as applied: ' + migration.version,
                    'applied_now': applied_now,
                }

        return 0, {'ok': True, 'applied_now': applied_now}
    except FaultPoint as exc:
        return 1, {'ok': False, 'error': str(exc), 'fault': os.environ.get(_FAULT_ENV)}
    except Exception as exc:
        return 1, {'ok': False, 'error': 'apply failed: %s' % exc}
    finally:
        lock.release()


def recover_command(
    db_path: str,
    migrations_dir: str,
    verify_cmd: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    lock = FileLock(db_path)
    try:
        lock.acquire()
    except LockBusy as exc:
        return 1, {'ok': False, 'error': str(exc), 'lock': exc.status}

    try:
        if not Path(db_path).exists():
            return 1, {'ok': False, 'error': 'database does not exist: ' + str(db_path)}

        conn = connect_db(db_path)
        try:
            ensure_v2(conn)
            op = get_operation(conn)
        finally:
            conn.close()

        if op is None:
            cleanup_temps(db_path)
            return 0, {'ok': True, 'message': 'nothing to recover'}

        version = str(op.get('version'))
        conn = connect_db(db_path)
        try:
            existing_applied = applied_row(conn, version)
            if existing_applied is not None:
                delete_operation(conn)
                cleanup_temps(db_path)
                return 0, {'ok': True, 'message': 'already applied', 'version': version}

            current = _state_from_conn(conn)
        finally:
            conn.close()

        expected_digest = op.get('expected_state_digest')
        current_digest = current.get('state_digest')

        if expected_digest and current_digest == expected_digest:
            effective_verify = verify_cmd if verify_cmd is not None else op.get('verify_cmd')
            rc, output = run_verify_command(effective_verify, db_path)
            if rc == 0:
                finalized = finalize_operation(db_path, op, effective_verify)
                cleanup_temps(db_path)
                return 0, {
                    'ok': True,
                    'action': 'promoted_to_applied',
                    'version': version,
                    'verified_snapshot': finalized.get('verified_snapshot'),
                }
            reason = 'recover verification failed with exit code %d: %s' % (rc, output[-2000:])
        elif op.get('pre_state_digest') and current_digest == op.get('pre_state_digest'):
            reason = 'SQL transaction was not applied'
        else:
            reason = 'current logical state is neither pre-state nor expected post-state'

        try:
            rollback_info = rollback_operation(db_path, op, reason)
        except Exception as exc:
            return 1, {'ok': False, 'error': 'recovery rollback failed: %s' % exc, 'version': version}

        cleanup_temps(db_path)
        return 0, {
            'ok': True,
            'action': 'restored_pre_snapshot_and_rejected',
            'version': version,
            'rollback': rollback_info,
        }
    except Exception as exc:
        return 1, {'ok': False, 'error': 'recover failed: %s' % exc}
    finally:
        lock.release()


def migrate_state_command(db_path: str) -> Tuple[int, Dict[str, Any]]:
    lock = FileLock(db_path)
    try:
        lock.acquire()
    except LockBusy as exc:
        return 1, {'ok': False, 'error': str(exc), 'lock': exc.status}

    try:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = connect_db(db_path)
        try:
            migrated = ensure_v2(conn)
            meta_rows = conn.execute('SELECT key, value FROM schemaguard_meta ORDER BY key').fetchall()
            meta = {str(row['key']): str(row['value']) for row in meta_rows}
        finally:
            conn.close()
        return 0, {
            'ok': True,
            'changed': migrated,
            'metadata_version': meta.get('tool_schema_version'),
            'schema_fingerprint': meta.get('schema_fingerprint'),
        }
    except Exception as exc:
        return 1, {'ok': False, 'error': 'migrate-state failed: %s' % exc}
    finally:
        lock.release()
