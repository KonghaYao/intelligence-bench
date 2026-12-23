import hashlib
import shutil
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .diagnostics import build_report
from .lock import FileLock, LockBusy
from .metadata import applied_rows
from .snapshot import cleanup_temps
from .util import atomic_write_bytes, connect_db, state_dir


def _archived_bytes(row: Dict[str, Any]) -> bytes:
    value = row.get('sql_text')
    if value is None:
        return b''
    if isinstance(value, bytes):
        return value
    return str(value).encode('utf-8')


def _cleanup_temp_artifacts(db_path: str) -> List[str]:
    removed: List[str] = []
    tmp_dir = state_dir(db_path) / 'tmp'
    if tmp_dir.exists():
        for path in tmp_dir.iterdir():
            try:
                if path.is_file() or path.is_symlink():
                    path.unlink()
                    removed.append(str(path))
            except OSError:
                pass
    cleanup_temps(db_path)
    return removed


def doctor_command(
    db_path: str,
    migrations_dir: str,
    repair: bool = False,
    verify_cmd: str = None,
) -> Tuple[int, Dict[str, Any]]:
    if not repair:
        report = build_report(db_path, migrations_dir, ignore_lock=False)
        return (0 if report.get('ok') else 1), {
            'ok': bool(report.get('ok')),
            'mode': 'diagnose',
            'report': report,
        }

    lock = FileLock(db_path)
    try:
        lock.acquire()
    except LockBusy as exc:
        return 1, {'ok': False, 'error': str(exc), 'lock': exc.status, 'mode': 'repair'}

    try:
        if not Path(db_path).exists():
            return 1, {'ok': False, 'error': 'database does not exist: ' + str(db_path)}

        report_before = build_report(db_path, migrations_dir, ignore_lock=True)
        actions: List[Dict[str, Any]] = []

        removed = _cleanup_temp_artifacts(db_path)
        for path in removed:
            actions.append({'action': 'removed_temp', 'path': path})

        conn = connect_db(db_path)
        try:
            rows = applied_rows(conn)
        finally:
            conn.close()

        migrations_path = Path(migrations_dir)
        migrations_path.mkdir(parents=True, exist_ok=True)

        for row in rows:
            version = str(row.get('version'))
            expected = str(row.get('checksum'))
            archive = _archived_bytes(row)
            archive_digest = hashlib.sha256(archive).hexdigest()
            if archive_digest != expected:
                actions.append(
                    {
                        'action': 'cannot_repair_archive',
                        'version': version,
                        'reason': 'archived SQL digest does not match recorded checksum',
                    }
                )
                continue

            filename = Path(str(row.get('filename', ''))).name
            if not filename:
                continue
            target = migrations_path / filename
            try:
                current = target.read_bytes()
                current_digest = hashlib.sha256(current).hexdigest()
            except FileNotFoundError:
                current_digest = None

            if current_digest != expected:
                atomic_write_bytes(target, archive)
                written_digest = hashlib.sha256(target.read_bytes()).hexdigest()
                if written_digest != expected:
                    actions.append(
                        {
                            'action': 'repair_failed',
                            'version': version,
                            'path': str(target),
                        }
                    )
                else:
                    actions.append(
                        {
                            'action': 'restored_migration_file',
                            'version': version,
                            'path': str(target),
                            'checksum': expected,
                        }
                    )

        report_after = build_report(db_path, migrations_dir, ignore_lock=True)
        ok = bool(report_after.get('ok'))
        payload = {
            'ok': ok,
            'mode': 'repair',
            'actions': actions,
            'report_before': report_before,
            'report_after': report_after,
        }
        if report_after.get('schema_drift', {}).get('detected'):
            payload['manual_action_required'] = (
                'Unrecorded schema drift was not modified. Use restore --snapshot latest explicitly.'
            )
        return (0 if ok else 1), payload
    except Exception as exc:
        return 1, {'ok': False, 'error': 'doctor repair failed: %s' % exc, 'mode': 'repair'}
    finally:
        lock.release()
