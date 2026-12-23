import os
import time
import uuid
import threading
from .util import ensure_dir, atomic_write_json, read_json, append_jsonl, file_lock
from .config import load_config
from .errors import SegmentDError

def readers_dir(store):
    return os.path.join(store, 'readers')

def gc_guard_path(store):
    return os.path.join(store, 'locks', 'gc_guard.lock')

class Lease:
    def __init__(self, store, generation, segments, ttl=None):
        self.store = store
        self.generation = int(generation)
        self.segments = sorted(set(segments or []))
        cfg = load_config(store)
        self.ttl = float(ttl if ttl is not None else cfg.get('reader_lease_ttl_seconds', 15.0))
        self.id = uuid.uuid4().hex
        self.path = os.path.join(readers_dir(store), 'reader-' + str(os.getpid()) + '-' + self.id + '.json')
        self.stop_event = threading.Event()
        self.thread = None

    def acquire(self):
        ensure_dir(readers_dir(self.store))
        payload = {
            'id': self.id,
            'pid': os.getpid(),
            'generation': self.generation,
            'segments': self.segments,
            'ttl': self.ttl,
            'created_at': time.time(),
        }
        atomic_write_json(self.path, payload)
        interval = max(0.5, min(5.0, self.ttl / 3.0 if self.ttl > 0 else 0.5))

        def beat():
            while not self.stop_event.wait(interval):
                try:
                    os.utime(self.path, None)
                except FileNotFoundError:
                    try:
                        atomic_write_json(self.path, payload)
                    except Exception:
                        pass
                except Exception:
                    pass

        self.thread = threading.Thread(target=beat, daemon=True)
        self.thread.start()
        return self

    def release(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=1.0)
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        except Exception:
            pass

    def __enter__(self):
        return self.acquire()

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False

def list_active_leases(store, cleanup_expired=True, config=None):
    d = readers_dir(store)
    if not os.path.isdir(d):
        return []
    cfg = config or load_config(store)
    default_ttl = float(cfg.get('reader_lease_ttl_seconds', 15.0))
    active = []
    now = time.time()
    for name in sorted(os.listdir(d)):
        if not name.endswith('.json'):
            continue
        p = os.path.join(d, name)
        try:
            st = os.stat(p)
        except FileNotFoundError:
            continue
        age = now - st.st_mtime
        data = read_json(p, None)
        ttl = default_ttl
        if isinstance(data, dict):
            try:
                ttl = float(data.get('ttl', default_ttl))
            except Exception:
                ttl = default_ttl
        if data is None or age > ttl:
            if cleanup_expired:
                try:
                    os.unlink(p)
                except Exception:
                    pass
                append_jsonl(os.path.join(store, 'metrics', 'leases_reclaimed.jsonl'), {
                    'ts': time.time(),
                    'event': 'expired_lease_reclaimed',
                    'path': name,
                    'age_seconds': age,
                    'ttl_seconds': ttl,
                    'generation': data.get('generation') if isinstance(data, dict) else None,
                    'policy': 'ttl_heartbeat_expiry',
                })
            continue
        item = dict(data)
        item['_path'] = p
        active.append(item)
    return active

def active_lease_segment_ids(store, config=None, cleanup_expired=True):
    out = set()
    for lease in list_active_leases(store, cleanup_expired=cleanup_expired, config=config):
        for sid in lease.get('segments', []):
            out.add(sid)
    return out
