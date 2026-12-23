import json
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .diagnostics import build_report
from .lock import FileLock, LockBusy
from .snapshot import latest_verified, make_evidence_copy, restore_from_file
from .util import now_iso, now_ns, state_dir


def restore_command(
    db_path: str,
    migrations_dir: str,
    snapshot: str = 'latest',
) -> Tuple[int, Dict[str, Any]]:
    lock = FileLock(db_path)
    try:
        lock.acquire()
    except LockBusy as exc:
        return 1, {'ok': False, 'error': str(exc), 'lock': exc.status}

    try:
        if not Path(db_path).exists():
            return 1, {'ok': False, 'error': 'database does not exist: ' + str(db_path)}

        if snapshot == 'latest':
            target = latest_verified(db_path)
            if target is None:
                return 1, {'ok': False, 'error': 'no verified snapshot is available'}
        else:
            target = Path(snapshot)
            if not target.exists():
                return 1, {'ok': False, 'error': 'snapshot does not exist: ' + str(target)}

        forensic = make_evidence_copy(db_path, 'forensic', 'restore-' + now_ns().__str__())

        restore_from_file(str(target), db_path)

        evidence_dir = state_dir(db_path) / 'restore_evidence'
        evidence_dir.mkdir(parents=True, exist_ok=True)
        evidence_path = evidence_dir / ('restore-%d.json' % now_ns())
        evidence = {
            'created_at': now_iso(),
            'snapshot': str(target.resolve()),
            'forensic_copy': str(forensic),
            'db': str(Path(db_path).resolve()),
        }
        evidence_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding='utf-8')

        report = build_report(db_path, migrations_dir, ignore_lock=True)
        return (0 if report.get('ok') else 1), {
            'ok': bool(report.get('ok')),
            'restored_from': str(target.resolve()),
            'forensic_copy': str(forensic),
            'evidence': str(evidence_path.resolve()),
            'report': report,
        }
    except Exception as exc:
        return 1, {'ok': False, 'error': 'restore failed: %s' % exc}
    finally:
        lock.release()
