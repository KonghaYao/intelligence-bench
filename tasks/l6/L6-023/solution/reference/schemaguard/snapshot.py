import glob
import json
import os
import shutil
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from .util import (
    atomic_write_json,
    connect_db,
    json_compact,
    now_iso,
    now_ns,
    remove_if_exists,
    state_dir,
)


def _manifest_path(db_path: str) -> Path:
    return state_dir(db_path) / 'manifest.json'


def _read_manifest(db_path: str) -> Dict[str, Any]:
    path = _manifest_path(db_path)
    if not path.exists():
        return {'snapshots': []}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(data, dict) and isinstance(data.get('snapshots'), list):
            return data
    except (OSError, ValueError):
        pass
    return {'snapshots': []}


def _append_manifest(db_path: str, record: Dict[str, Any]) -> None:
    manifest = _read_manifest(db_path)
    manifest['snapshots'].append(record)
    atomic_write_json(_manifest_path(db_path), manifest)


def backup_database(src: str, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    src_conn = connect_db(src)
    dst_conn = sqlite3.connect(str(dst), timeout=30.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()
    return dst


def create_snapshot(
    db_path: str,
    kind: str,
    version: Optional[str] = None,
    directory: Optional[Path] = None,
) -> Path:
    if directory is None:
        directory = state_dir(db_path) / 'snapshots'
    directory.mkdir(parents=True, exist_ok=True)
    safe_version = 'none' if version is None else str(version).replace('/', '_').replace('\\', '_')
    filename = '%s-%s-%d.sqlite3' % (kind, safe_version, now_ns())
    target = directory / filename
    backup_database(db_path, target)
    record = {
        'kind': kind,
        'version': version,
        'path': str(target.resolve()),
        'created_at': now_iso(),
        'created_at_ns': now_ns(),
    }
    _append_manifest(db_path, record)
    return target.resolve()


def make_evidence_copy(db_path: str, kind: str, version: str) -> Path:
    directory = state_dir(db_path) / 'forensics'
    directory.mkdir(parents=True, exist_ok=True)
    safe_version = str(version).replace('/', '_').replace('\\', '_')
    target = directory / ('%s-%s-%d.sqlite3' % (kind, safe_version, now_ns()))
    backup_database(db_path, target)
    _append_manifest(
        db_path,
        {
            'kind': kind,
            'version': version,
            'path': str(target.resolve()),
            'created_at': now_iso(),
            'created_at_ns': now_ns(),
        },
    )
    return target.resolve()


def _validate_sqlite_file(path: Path) -> None:
    conn = sqlite3.connect(str(path), timeout=30.0)
    try:
        row = conn.execute('PRAGMA quick_check').fetchone()
        if row is None or str(row[0]).lower() != 'ok':
            raise RuntimeError('snapshot quick_check failed: %s' % (row[0] if row else 'no result'))
    finally:
        conn.close()


def restore_from_file(snapshot_path: str, db_path: str) -> None:
    source = Path(snapshot_path)
    if not source.exists():
        raise FileNotFoundError('snapshot not found: ' + snapshot_path)
    _validate_sqlite_file(source)

    db = Path(db_path)
    db.parent.mkdir(parents=True, exist_ok=True)
    temp = db.with_name('.%s.restore-%s.tmp' % (db.name, uuid.uuid4().hex))
    try:
        shutil.copy2(source, temp)
        _validate_sqlite_file(temp)
        for suffix in ('-wal', '-shm', '-journal'):
            remove_if_exists(Path(str(db) + suffix))
        os.replace(temp, db)
        for suffix in ('-wal', '-shm', '-journal'):
            remove_if_exists(Path(str(db) + suffix))
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def latest_verified(db_path: str) -> Optional[Path]:
    candidates: List[tuple] = []
    manifest = _read_manifest(db_path)
    for record in manifest.get('snapshots', []):
        if record.get('kind') != 'verified':
            continue
        path = Path(str(record.get('path', '')))
        if path.exists():
            candidates.append((int(record.get('created_at_ns', 0)), str(path)))

    snap_dir = state_dir(db_path) / 'snapshots'
    if snap_dir.exists():
        for path in snap_dir.glob('verified-*.sqlite3'):
            try:
                stat = path.stat()
            except OSError:
                continue
            candidates.append((int(stat.st_mtime_ns), str(path)))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return Path(candidates[-1][1])


def cleanup_temps(db_path: str) -> None:
    tmp_dir = state_dir(db_path) / 'tmp'
    if tmp_dir.exists():
        for path in tmp_dir.iterdir():
            try:
                if path.is_file() or path.is_symlink():
                    path.unlink()
            except OSError:
                pass

    db = Path(db_path)
    if db.parent.exists():
        for pattern in ('.%s.restore-*.tmp' % db.name, '.%s.restore-*.tmp' % db.name):
            for path in glob.glob(str(db.parent / pattern)):
                try:
                    Path(path).unlink()
                except OSError:
                    pass
