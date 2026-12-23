import os
import signal
from .util import (
    atomic_write_json, read_json, checksum_obj, fsync_dir, append_jsonl,
    now_iso, ensure_dir, safe_unlink
)
from .errors import SegmentDError

def manifest_path(store):
    return os.path.join(store, 'manifest.json')

def prev_manifest_path(store):
    return os.path.join(store, 'manifest.prev.json')

def history_dir(store):
    return os.path.join(store, 'manifests')

def segments_dir(store):
    return os.path.join(store, 'segments')

def locks_dir(store):
    return os.path.join(store, 'locks')

def write_lock_path(store):
    return os.path.join(locks_dir(store), 'write.lock')

def maintenance_lock_path(store):
    return os.path.join(locks_dir(store), 'maintenance.lock')

def state_dir(store):
    return os.path.join(store, 'state')

def validate_manifest(m):
    if not isinstance(m, dict):
        raise SegmentDError('MANIFEST_CORRUPT', 'manifest is not an object')
    if m.get('format_version') != 2:
        raise SegmentDError('MANIFEST_CORRUPT', 'unsupported manifest format')
    if not isinstance(m.get('generation'), int):
        raise SegmentDError('MANIFEST_CORRUPT', 'manifest generation missing')
    if not isinstance(m.get('segments'), list):
        raise SegmentDError('MANIFEST_CORRUPT', 'manifest segments missing')
    ck = m.get('checksum')
    if not ck or ck != checksum_obj(m):
        raise SegmentDError('MANIFEST_CORRUPT', 'manifest checksum mismatch')
    return m

def read_manifest_file(path):
    data = read_json(path, None)
    if data is None:
        raise SegmentDError('MANIFEST_CORRUPT', 'manifest file is unreadable: ' + path)
    return validate_manifest(data)

def load_manifest(store, recover=True):
    p = manifest_path(store)
    if not os.path.exists(p):
        return None
    try:
        return read_manifest_file(p)
    except Exception as exc:
        if not recover:
            return None
        pp = prev_manifest_path(store)
        if os.path.exists(pp):
            try:
                prev = read_manifest_file(pp)
            except Exception as exc2:
                raise SegmentDError('MANIFEST_CORRUPT', 'current and previous manifests are corrupt', details={'current': str(exc), 'previous': str(exc2)})
            atomic_write_json(p, prev)
            append_jsonl(os.path.join(store, 'metrics', 'recovery.jsonl'), {
                'ts': now_iso(), 'event': 'manifest_recovered', 'generation': prev.get('generation')
            })
            return prev
        raise SegmentDError('MANIFEST_CORRUPT', 'manifest is corrupt and no previous manifest exists', details={'error': str(exc)})

def make_manifest(store, generation, schema_version, schema, segments, commit_seq, previous_generation=None, extra=None):
    m = {
        'format_version': 2,
        'generation': int(generation),
        'schema_version': int(schema_version),
        'schema': schema,
        'segments': segments,
        'commit_seq': int(commit_seq),
        'created_at': now_iso(),
        'previous_generation': previous_generation,
    }
    if extra:
        m.update(extra)
    m['checksum'] = checksum_obj(m)
    return m

def history_filename(generation, checksum):
    return 'manifest-gen-%06d-%s.json' % (int(generation), str(checksum)[:12])

def write_history(store, m):
    d = history_dir(store)
    ensure_dir(d)
    p = os.path.join(d, history_filename(m['generation'], m['checksum']))
    if not os.path.exists(p):
        atomic_write_json(p, m)

def publish_manifest(store, new_manifest, save_prev=True, fault_cb=None):
    m = dict(new_manifest)
    m['checksum'] = checksum_obj(m)
    validate_manifest(m)
    current = load_manifest(store, recover=True)
    if save_prev and current is not None:
        atomic_write_json(prev_manifest_path(store), current)
    write_history(store, m)
    fp = os.environ.get('SEGMENTD_FAULT_POINT')

    def cb(phase):
        if fault_cb:
            fault_cb(phase)
        if phase == 'before_replace' and fp in ('manifest_tmp', 'manifest_before_switch', 'manifest'):
            os.kill(os.getpid(), signal.SIGKILL)
        if phase == 'after_replace' and fp in ('manifest_switch', 'manifest_after_switch'):
            os.kill(os.getpid(), signal.SIGKILL)

    atomic_write_json(manifest_path(store), m, fault_cb=cb)
    return m

def next_generation(store):
    max_gen = 0
    for p in (manifest_path(store), prev_manifest_path(store)):
        try:
            m = read_manifest_file(p)
            max_gen = max(max_gen, int(m.get('generation', 0)))
        except Exception:
            pass
    d = history_dir(store)
    if os.path.isdir(d):
        for name in os.listdir(d):
            if name.startswith('manifest-gen-') and name.endswith('.json'):
                rest = name[len('manifest-gen-'):]
                part = rest.split('-', 1)[0]
                try:
                    max_gen = max(max_gen, int(part))
                except Exception:
                    pass
    return max_gen + 1

def manifest_for_generation(store, generation):
    generation = int(generation)
    if generation == 0:
        return None
    try:
        cur = load_manifest(store, recover=False)
        if cur is not None and int(cur.get('generation')) == generation:
            return cur
    except Exception:
        pass
    try:
        prev = read_manifest_file(prev_manifest_path(store))
        if int(prev.get('generation')) == generation:
            return prev
    except Exception:
        pass
    d = history_dir(store)
    if os.path.isdir(d):
        for name in sorted(os.listdir(d), reverse=True):
            if not (name.startswith('manifest-gen-') and name.endswith('.json')):
                continue
            try:
                m = read_manifest_file(os.path.join(d, name))
                if int(m.get('generation')) == generation:
                    return m
            except Exception:
                continue
    return None

def manifest_segment_ids(m):
    if not m:
        return set()
    return set(seg.get('id') for seg in m.get('segments', []) if seg.get('id'))

def verify_manifest_segments(store, m):
    from .segment import read_segment
    for meta in m.get('segments', []):
        read_segment(store, meta)
    return True
