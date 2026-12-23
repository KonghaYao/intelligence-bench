import os
import time
import signal
import uuid
from .util import file_lock, read_json, append_jsonl, now_iso
from .config import load_config
from .manifest import (
    load_manifest, prev_manifest_path, read_manifest_file, segments_dir,
    manifest_segment_ids, write_lock_path, state_dir
)
from .leases import list_active_leases, gc_guard_path
from .metrics import record_gc, record_event

def _read_migration_protect(store):
    p = os.path.join(state_dir(store), 'migration.json')
    data = read_json(p, None)
    out = set()
    if isinstance(data, dict) and not data.get('complete'):
        for meta in data.get('segment_metas', []) or []:
            if isinstance(meta, dict) and meta.get('id'):
                out.add(meta.get('id'))
        for sid in data.get('segment_ids', []) or []:
            out.add(sid)
    return out

def _gc_internal(store, clean_expired=True):
    cfg = load_config(store)
    with file_lock(gc_guard_path(store), shared=False):
        try:
            current = load_manifest(store, recover=True)
        except Exception:
            current = None
        prev = None
        try:
            prev = read_manifest_file(prev_manifest_path(store))
        except Exception:
            prev = None
        protect = set()
        protect.update(manifest_segment_ids(current))
        protect.update(manifest_segment_ids(prev))
        for lease in list_active_leases(store, cleanup_expired=clean_expired, config=cfg):
            for sid in lease.get('segments', []):
                protect.add(sid)
        protect.update(_read_migration_protect(store))
        d = segments_dir(store)
        deleted = []
        deleted_bytes = 0
        if os.path.isdir(d):
            for name in sorted(os.listdir(d)):
                p = os.path.join(d, name)
                if not name.endswith('.json') or name.startswith('.tmp'):
                    continue
                sid = name[:-5]
                if sid in protect:
                    continue
                try:
                    size = os.path.getsize(p)
                except Exception:
                    size = 0
                trash_dir = os.path.join(store, 'trash')
                os.makedirs(trash_dir, exist_ok=True)
                trash = os.path.join(trash_dir, name + '.' + uuid.uuid4().hex)
                try:
                    os.replace(p, trash)
                    try:
                        os.unlink(trash)
                    except Exception:
                        pass
                except Exception:
                    try:
                        os.unlink(p)
                    except Exception:
                        pass
                deleted.append(sid)
                deleted_bytes += size
                fp = os.environ.get('SEGMENTD_FAULT_POINT')
                if fp in ('gc', 'reclaim', 'old_segment_gc'):
                    os.kill(os.getpid(), signal.SIGKILL)
            for name in sorted(os.listdir(d)):
                if name.startswith('.tmp-') or '.tmp.' in name:
                    try:
                        os.unlink(os.path.join(d, name))
                    except Exception:
                        pass
        trash_dir = os.path.join(store, 'trash')
        if os.path.isdir(trash_dir):
            for name in os.listdir(trash_dir):
                try:
                    os.unlink(os.path.join(trash_dir, name))
                except Exception:
                    pass
        result = {'deleted_ids': deleted, 'deleted_count': len(deleted), 'deleted_bytes': deleted_bytes, 'protected_count': len(protect)}
        if deleted:
            record_gc(store, {
                'event': 'gc', 'deleted_count': len(deleted), 'deleted_bytes': deleted_bytes,
                'deleted_ids': deleted[:100], 'protected_count': len(protect),
            })
            record_event(store, 'gc', deleted_count=len(deleted), deleted_bytes=deleted_bytes, protected_count=len(protect))
        return result

def gc_store(store, take_write_lock=True, clean_expired=True):
    if take_write_lock:
        with file_lock(write_lock_path(store)):
            return _gc_internal(store, clean_expired=clean_expired)
    return _gc_internal(store, clean_expired=clean_expired)
