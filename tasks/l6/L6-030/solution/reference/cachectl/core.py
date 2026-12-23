import os
import time
import json
import tempfile
import shutil
import threading
import hashlib
from .util import (
    now, canonical, atomic_write_bytes, atomic_write_json, read_json,
    append_jsonl, read_jsonl, fsync_dir, dir_size, FileLock, quarantine_file,
    maybe_crash, safe_rel, sha256_bytes, pid_alive, random_suffix
)


DEFAULT_CONFIG = {
    'schema': 2,
    'quota_bytes': 0,
    'degraded_recover_ratio': 0.85,
    'reshard_wait_ms': 1.0,
    'reshard_window': 200,
    'reshard_min_samples': 6,
    'reshard_cooldown_s': 2.0,
    'max_shards': 8,
    'lease_ttl_s': 12.0,
    'singleflight_wait_s': 1.5,
    'gc_min_age_s': 0.0,
    'margin_bytes': 16384
}


class CorruptObject(Exception):
    def __init__(self, sha):
        super().__init__('corrupt object ' + str(sha))
        self.sha = sha


class MissingObject(Exception):
    def __init__(self, sha):
        super().__init__('missing object ' + str(sha))
        self.sha = sha


class WriteLease:
    def __init__(self, cache, key, token, ttl):
        self.cache = cache
        self.key = key
        self.token = token
        self.ttl = ttl
        self.path = cache.write_lease_path(key)
        self.stop_event = threading.Event()
        self.lost = False
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        interval = max(0.25, float(self.ttl) / 3.0)
        while not self.stop_event.wait(interval):
            self.renew()

    def renew(self):
        with self.lock:
            if self.stop_event.is_set():
                return
            try:
                with FileLock(self.cache.key_lock_path(self.key)):
                    d = read_json(self.path)
                    if not d or d.get('token') != self.token:
                        self.lost = True
                        return
                    d['expires'] = now() + float(self.ttl)
                    d['pid'] = os.getpid()
                    atomic_write_json(self.path, d)
            except Exception:
                pass

    def release(self):
        self.stop_event.set()
        try:
            self.thread.join(timeout=0.2)
        except Exception:
            pass
        with self.lock:
            try:
                with FileLock(self.cache.key_lock_path(self.key)):
                    d = read_json(self.path)
                    if d and d.get('token') == self.token:
                        try:
                            os.unlink(self.path)
                        except OSError:
                            pass
            except Exception:
                pass


class ReadLease:
    def __init__(self, cache, path, token, ttl):
        self.cache = cache
        self.path = path
        self.token = token
        self.ttl = ttl
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        interval = max(0.3, float(self.ttl) / 3.0)
        while not self.stop_event.wait(interval):
            self.renew()

    def renew(self):
        with self.lock:
            if self.stop_event.is_set():
                return
            try:
                d = read_json(self.path)
                if not d or d.get('token') != self.token:
                    return
                d['expires'] = now() + float(self.ttl)
                atomic_write_json(self.path, d)
            except Exception:
                pass

    def release(self):
        self.stop_event.set()
        try:
            self.thread.join(timeout=0.2)
        except Exception:
            pass
        with self.lock:
            try:
                os.unlink(self.path)
            except OSError:
                pass


class Cache:
    def __init__(self, root, initialize=True):
        self.root = os.path.abspath(root)
        self.objects_dir = os.path.join(self.root, 'objects')
        self.tmp_dir = os.path.join(self.root, 'tmp')
        self.shards_dir = os.path.join(self.root, 'shards')
        self.leases_dir = os.path.join(self.root, 'leases')
        self.metrics_dir = os.path.join(self.root, 'metrics')
        self.events_path = os.path.join(self.metrics_dir, 'events.jsonl')
        self.decisions_path = os.path.join(self.metrics_dir, 'decisions.jsonl')
        self.locks_dir = os.path.join(self.root, 'locks')
        self.state_dir = os.path.join(self.root, 'state')
        self.meta_dir = os.path.join(self.root, 'meta')
        self.usage_dir = os.path.join(self.meta_dir, 'usage')
        self.compat_dir = os.path.join(self.root, 'compat', 'v1')
        self.reservations_dir = os.path.join(self.root, 'reservations')
        self.route_history_dir = os.path.join(self.root, 'route_history')
        self.route_path = os.path.join(self.root, 'route.json')
        self.config_path = os.path.join(self.root, 'config.json')
        self.gc_lock_path = os.path.join(self.locks_dir, 'gc.lock')
        self.gov_lock_path = os.path.join(self.locks_dir, 'governance.lock')
        self.reshard_lock_path = os.path.join(self.locks_dir, 'reshard.lock')
        self.reshard_state_path = os.path.join(self.state_dir, 'reshard.json')
        self.governance_state_path = os.path.join(self.state_dir, 'governance.json')
        self.controller_state_path = os.path.join(self.state_dir, 'controller.json')
        self.migration_state_path = os.path.join(self.root, 'migration', 'state.json')
        if initialize:
            self.init_layout()

    def init_layout(self):
        dirs = [
            self.root, self.objects_dir, self.tmp_dir, self.shards_dir,
            self.leases_dir, self.metrics_dir, self.locks_dir, self.state_dir,
            self.meta_dir, self.usage_dir, self.compat_dir, self.reservations_dir,
            self.route_history_dir, os.path.join(self.root, 'quarantine'),
            os.path.join(self.root, 'migration')
        ]
        for d in dirs:
            os.makedirs(d, exist_ok=True)
        if not os.path.exists(self.config_path):
            atomic_write_json(self.config_path, DEFAULT_CONFIG)
        if not os.path.exists(self.route_path):
            route = {
                'version': 1,
                'created': now(),
                'shards': [{'id': 0, 'lo': 0, 'hi': 65536}]
            }
            self.write_route(route)
        os.makedirs(self.shard_dir(0), exist_ok=True)

    def load_config(self):
        cfg = dict(DEFAULT_CONFIG)
        d = read_json(self.config_path, {})
        if isinstance(d, dict):
            cfg.update(d)
        return cfg

    def update_config(self, values):
        with FileLock(self.gov_lock_path):
            cfg = self.load_config()
            cfg.update(values)
            atomic_write_json(self.config_path, cfg)
        return cfg

    def record_event(self, type_name, **fields):
        obj = {'ts': now(), 'pid': os.getpid(), 'type': type_name}
        obj.update(fields)
        append_jsonl(self.events_path, obj)

    def record_decision(self, obj):
        d = {'ts': now(), 'pid': os.getpid()}
        d.update(obj)
        append_jsonl(self.decisions_path, d)

    def key_lock_path(self, key):
        return os.path.join(self.locks_dir, 'key_' + key + '.lock')

    def shard_lock_path(self, shard_id):
        return os.path.join(self.locks_dir, 'shard_' + str(shard_id) + '.lock')

    def object_lock_path(self, sha):
        return os.path.join(self.locks_dir, 'obj_' + sha + '.lock')

    def write_lease_path(self, key):
        return os.path.join(self.leases_dir, 'write_' + key + '.json')

    def shard_dir(self, shard_id):
        return os.path.join(self.shards_dir, str(shard_id))

    def pointer_path(self, key, shard_id):
        return os.path.join(self.shard_dir(shard_id), key + '.json')

    def object_path(self, sha):
        return os.path.join(self.objects_dir, sha[:2], sha)

    def get_route(self):
        r = read_json(self.route_path)
        if not isinstance(r, dict) or 'shards' not in r:
            r = {'version': 1, 'created': now(), 'shards': [{'id': 0, 'lo': 0, 'hi': 65536}]}
        return r

    def write_route(self, route):
        atomic_write_json(self.route_path, route)
        v = int(route.get('version', 1))
        atomic_write_json(os.path.join(self.route_history_dir, 'route.v' + str(v) + '.json'), route)

    def shard_for(self, key, route=None):
        r = route or self.get_route()
        if len(key) >= 8:
            val = int(key[:8], 16)
        else:
            val = int(hashlib.sha256(key.encode('utf-8')).hexdigest()[:8], 16)
        pos = (val * 65536) // 4294967296
        for sh in r.get('shards', []):
            if int(sh['lo']) <= pos < int(sh['hi']):
                return int(sh['id'])
        shards = r.get('shards', [])
        return int(shards[-1]['id']) if shards else 0

    def _manifest_valid(self, m, key=None):
        if not isinstance(m, dict):
            return False
        if key is not None and m.get('key') != key:
            return False
        outs = m.get('outputs')
        if not isinstance(outs, list):
            return False
        for o in outs:
            if not isinstance(o, dict):
                return False
            if not o.get('path') or not o.get('sha256'):
                return False
            if 'size' not in o or 'mode' not in o:
                return False
        return True

    def _load_pointer_file(self, path, key):
        if not os.path.exists(path):
            return None
        m = read_json(path)
        if self._manifest_valid(m, key):
            return m
        quarantine_file(self.root, 'manifests', path, name=key + '.json')
        self.record_event('corruption', kind='manifest', key=key, path=path)
        return None

    def find_manifest(self, key, current_only=False):
        route = self.get_route()
        sid = self.shard_for(key, route)
        p = self.pointer_path(key, sid)
        m = self._load_pointer_file(p, key)
        if m is not None:
            return m, sid, p
        if current_only:
            return None, None, None
        try:
            names = os.listdir(self.shards_dir)
        except OSError:
            names = []
        for name in sorted(names):
            try:
                sid2 = int(name)
            except ValueError:
                continue
            if sid2 == sid:
                continue
            p2 = os.path.join(self.shards_dir, name, key + '.json')
            m2 = self._load_pointer_file(p2, key)
            if m2 is not None:
                return m2, sid2, p2
        return None, None, None

    def write_pointer(self, key, manifest, shard_id):
        d = self.shard_dir(shard_id)
        os.makedirs(d, exist_ok=True)
        path = self.pointer_path(key, shard_id)
        data = canonical(manifest).encode('utf-8')
        tmp = os.path.join(d, '.tmp.' + str(os.getpid()) + '.' + random_suffix())
        maybe_crash('commit_before_pointer')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, 'wb', closefd=True) as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        maybe_crash('manifest_temp_ready')
        os.replace(tmp, path)
        fsync_dir(d)
        return path

    def pointer_copies(self, key):
        out = []
        try:
            names = os.listdir(self.shards_dir)
        except OSError:
            names = []
        for name in sorted(names):
            p = os.path.join(self.shards_dir, name, key + '.json')
            if os.path.exists(p):
                out.append(p)
        return out

    def delete_pointers(self, key):
        for p in self.pointer_copies(key):
            try:
                os.unlink(p)
            except OSError:
                pass

    def invalidate_key(self, key):
        moved = 0
        for p in self.pointer_copies(key):
            q = quarantine_file(self.root, 'manifests', p, name=key + '.json')
            if q:
                moved += 1
        return moved

    def _live_lease_data(self, d):
        if not isinstance(d, dict):
            return False
        try:
            if float(d.get('expires', 0)) <= now():
                return False
        except Exception:
            return False
        pid = d.get('pid')
        if pid is not None and not pid_alive(pid):
            return False
        return True

    def acquire_write_lease(self, key, wait_s=None, ttl_s=None):
        cfg = self.load_config()
        if wait_s is None:
            wait_s = float(cfg.get('singleflight_wait_s', 1.5))
        if ttl_s is None:
            ttl_s = float(cfg.get('lease_ttl_s', 12.0))
        path = self.write_lease_path(key)
        start = time.perf_counter()
        deadline = start + float(wait_s)
        while True:
            try:
                lock = FileLock(self.key_lock_path(key))
                with lock:
                    waited = (time.perf_counter() - start) * 1000.0
                    d = read_json(path)
                    if not self._live_lease_data(d):
                        token = os.urandom(16).hex()
                        payload = {
                            'token': token,
                            'pid': os.getpid(),
                            'key': key,
                            'expires': now() + float(ttl_s)
                        }
                        atomic_write_json(path, payload)
                        if waited > 0.05:
                            self.record_event('lock_wait', kind='key', key=key, wait_ms=waited)
                        return WriteLease(self, key, token, ttl_s)
            except Exception:
                pass
            if time.perf_counter() >= deadline:
                waited = (time.perf_counter() - start) * 1000.0
                self.record_event('lock_wait', kind='key_timeout', key=key, wait_ms=waited, timeout=1)
                return None
            time.sleep(0.02)

    def valid_write_lease(self, key, token):
        d = read_json(self.write_lease_path(key))
        if not isinstance(d, dict):
            return False
        if d.get('token') != token:
            return False
        try:
            return float(d.get('expires', 0)) > now()
        except Exception:
            return False

    def has_live_write_lease(self, key):
        return self._live_lease_data(read_json(self.write_lease_path(key)))

    def create_read_lease(self, keys, objects, ttl=None):
        if ttl is None:
            ttl = max(30.0, float(self.load_config().get('lease_ttl_s', 12.0)) * 2.0)
        token = os.urandom(16).hex()
        path = os.path.join(self.leases_dir, 'read_' + token + '.json')
        payload = {
            'token': token,
            'pid': os.getpid(),
            'keys': sorted(set(keys or [])),
            'objects': sorted(set(objects or [])),
            'expires': now() + float(ttl)
        }
        atomic_write_json(path, payload)
        return ReadLease(self, path, token, ttl)

    def active_leases(self):
        out = []
        try:
            names = os.listdir(self.leases_dir)
        except OSError:
            names = []
        for name in sorted(names):
            if not name.endswith('.json'):
                continue
            if not (name.startswith('write_') or name.startswith('read_')):
                continue
            p = os.path.join(self.leases_dir, name)
            d = read_json(p)
            if not self._live_lease_data(d):
                continue
            if name.startswith('write_') and 'key' not in d:
                stem = name[len('write_'):-len('.json')]
                d['key'] = stem
            out.append(d)
        return out

    def is_pinned(self, key=None, sha=None):
        leases = self.active_leases()
        for d in leases:
            if key is not None and d.get('key') == key:
                return True
            if key is not None and key in (d.get('keys') or []):
                return True
            if sha is not None and sha in (d.get('objects') or []):
                return True
        return False

    def put_object_from_file(self, src, sha):
        os.makedirs(self.tmp_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='obj-' + str(os.getpid()) + '-', dir=self.tmp_dir)
        h = hashlib.sha256()
        try:
            with os.fdopen(fd, 'wb', closefd=True) as out:
                with open(src, 'rb') as inp:
                    while True:
                        b = inp.read(1024 * 1024)
                        if not b:
                            break
                        h.update(b)
                        out.write(b)
                out.flush()
                os.fsync(out.fileno())
            if h.hexdigest() != sha:
                raise ValueError('object digest mismatch while staging')
            os.chmod(tmp, 0o644)
            maybe_crash('object_temp_ready')
            dest = self.object_path(sha)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.replace(tmp, dest)
            fsync_dir(os.path.dirname(dest))
            return dest
        except BaseException:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
            raise

    def put_object_bytes(self, data, sha=None):
        if sha is None:
            sha = sha256_bytes(data)
        os.makedirs(self.tmp_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='objm-' + str(os.getpid()) + '-', dir=self.tmp_dir)
        try:
            with os.fdopen(fd, 'wb', closefd=True) as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            if sha256_bytes(data) != sha:
                raise ValueError('object digest mismatch')
            os.chmod(tmp, 0o644)
            maybe_crash('object_temp_ready')
            dest = self.object_path(sha)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.replace(tmp, dest)
            fsync_dir(os.path.dirname(dest))
            return dest
        except BaseException:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
            raise

    def verify_object(self, sha):
        p = self.object_path(sha)
        if not os.path.isfile(p):
            return False
        try:
            return sha256_file_local(p) == sha
        except OSError:
            return False

    def quarantine_object(self, sha, key=None):
        p = self.object_path(sha)
        if not os.path.exists(p):
            return None
        with FileLock(self.object_lock_path(sha)):
            if not os.path.exists(p):
                return None
            q = quarantine_file(self.root, 'objects', p, name=sha)
            if q:
                self.record_event('corruption', kind='object', sha256=sha, key=key, quarantine=q)
            return q

    def read_object_to_file(self, sha, dest):
        p = self.object_path(sha)
        if not os.path.isfile(p):
            raise MissingObject(sha)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        h = hashlib.sha256()
        try:
            with open(p, 'rb') as inp, open(dest, 'wb') as out:
                while True:
                    b = inp.read(1024 * 1024)
                    if not b:
                        break
                    h.update(b)
                    out.write(b)
                out.flush()
                os.fsync(out.fileno())
        except OSError:
            try:
                if os.path.exists(dest):
                    os.unlink(dest)
            except OSError:
                pass
            raise MissingObject(sha)
        if h.hexdigest() != sha:
            try:
                os.unlink(dest)
            except OSError:
                pass
            self.quarantine_object(sha)
            raise CorruptObject(sha)
        return True


def sha256_file_local(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()
