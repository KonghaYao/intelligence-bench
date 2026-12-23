import os
import time
import json
from .core import Cache
from .util import (
    now, canonical, atomic_write_json, read_json, read_jsonl, dir_size,
    FileLock, maybe_crash, pid_alive, canonical
)


def unique_manifests(cache):
    by_key = {}
    try:
        names = os.listdir(cache.shards_dir)
    except OSError:
        names = []
    for name in sorted(names):
        d = os.path.join(cache.shards_dir, name)
        if not os.path.isdir(d):
            continue
        try:
            files = sorted(os.listdir(d))
        except OSError:
            files = []
        for fn in files:
            if not fn.endswith('.json'):
                continue
            key = fn[:-5]
            m = read_json(os.path.join(d, fn))
            if cache._manifest_valid(m, key):
                if key not in by_key:
                    by_key[key] = m
    return by_key


def manifest_shas(m):
    out = []
    seen = set()
    for o in (m or {}).get('outputs', []):
        s = o.get('sha256')
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def manifest_unique_size(m):
    sizes = {}
    for o in (m or {}).get('outputs', []):
        s = o.get('sha256')
        if s and s not in sizes:
            sizes[s] = int(o.get('size', 0))
    return sum(sizes.values()), sizes


def _reservation_list(cache):
    out = []
    try:
        names = os.listdir(cache.reservations_dir)
    except OSError:
        names = []
    for name in sorted(names):
        if not name.endswith('.json'):
            continue
        p = os.path.join(cache.reservations_dir, name)
        d = read_json(p)
        if not isinstance(d, dict):
            continue
        try:
            if float(d.get('expires', 0)) <= now():
                continue
        except Exception:
            continue
        pid = d.get('pid')
        if pid is not None and not pid_alive(pid):
            continue
        d['_path'] = p
        out.append(d)
    return out


def reservation_shas(cache):
    shas = set()
    for d in _reservation_list(cache):
        for s in d.get('shas') or []:
            shas.add(s)
    return shas


def _object_files(cache):
    out = []
    if not os.path.isdir(cache.objects_dir):
        return out
    for base, dirs, files in os.walk(cache.objects_dir):
        dirs.sort()
        files.sort()
        for fn in files:
            out.append(os.path.join(base, fn))
    return out


def _active_lease_objects_and_keys(cache):
    objs = set()
    keys = set()
    for d in cache.active_leases():
        k = d.get('key')
        if k:
            keys.add(k)
        for k2 in d.get('keys') or []:
            keys.add(k2)
        for s in d.get('objects') or []:
            objs.add(s)
    return keys, objs


def _pinned(cache, key=None, sha=None):
    if cache.is_pinned(key=key, sha=sha):
        return True
    for r in _reservation_list(cache):
        if key is not None and r.get('key') == key:
            return True
        if sha is not None and sha in (r.get('shas') or []):
            return True
    return False


def _cleanup_tmp_and_reservations(cache):
    try:
        for fn in os.listdir(cache.tmp_dir):
            p = os.path.join(cache.tmp_dir, fn)
            try:
                if os.path.isfile(p):
                    os.unlink(p)
            except OSError:
                pass
    except OSError:
        pass
    try:
        for fn in os.listdir(cache.reservations_dir):
            if not fn.endswith('.json'):
                continue
            p = os.path.join(cache.reservations_dir, fn)
            d = read_json(p)
            dead = False
            if not isinstance(d, dict):
                dead = True
            else:
                try:
                    if float(d.get('expires', 0)) <= now():
                        dead = True
                except Exception:
                    dead = True
                if d.get('pid') is not None and not pid_alive(d.get('pid')):
                    dead = True
            if dead:
                try:
                    os.unlink(p)
                except OSError:
                    pass
    except OSError:
        pass


def _sweep_unreferenced_locked(cache):
    manifests = unique_manifests(cache)
    refs = set()
    for m in manifests.values():
        refs.update(manifest_shas(m))
    lease_keys, lease_objs = _active_lease_objects_and_keys(cache)
    for k in lease_keys:
        m = manifests.get(k)
        if m:
            refs.update(manifest_shas(m))
    refs.update(lease_objs)
    refs.update(reservation_shas(cache))
    removed = 0
    freed = 0
    for p in _object_files(cache):
        sha = os.path.basename(p)
        if sha in refs:
            continue
        if _pinned(cache, sha=sha):
            continue
        try:
            sz = os.path.getsize(p)
            os.unlink(p)
            removed += 1
            freed += sz
        except OSError:
            pass
    return removed, freed


def _usage_meta_path(cache, key):
    return os.path.join(cache.usage_dir, key + '.json')


def read_usage_meta(cache, key):
    d = read_json(_usage_meta_path(cache, key), {})
    if not isinstance(d, dict):
        d = {}
    return {
        'access_count': int(d.get('access_count', 0)),
        'last_access': float(d.get('last_access', 0.0)),
        'rebuild_cost_ms': float(d.get('rebuild_cost_ms', 0.0)),
        'size_bytes': int(d.get('size_bytes', 0))
    }


def value_density(access_count, rebuild_cost_ms, size_bytes):
    num = (1.0 + float(access_count)) * (1.0 + float(rebuild_cost_ms) / 1000.0)
    den = 1.0 + float(max(0, size_bytes)) / 1024.0
    return num / den


class Governance:
    def __init__(self, cache):
        self.cache = cache

    def _read_gov_state(self):
        d = read_json(self.cache.governance_state_path, {})
        if not isinstance(d, dict):
            d = {}
        if 'degraded' not in d:
            d['degraded'] = False
        return d

    def _write_gov_state(self, d):
        atomic_write_json(self.cache.governance_state_path, d)

    def set_degraded(self, degraded, reason):
        d = self._read_gov_state()
        old = bool(d.get('degraded'))
        d['degraded'] = bool(degraded)
        d['updated'] = now()
        if degraded:
            d['reason'] = reason
        self._write_gov_state(d)
        if old != bool(degraded):
            self.cache.record_event('degrade' if degraded else 'recover', reason=reason)

    def update_usage(self, key, manifest, rebuild_cost_ms, hit=False):
        with FileLock(self.cache.gov_lock_path):
            m = read_usage_meta(self.cache, key)
            if hit:
                m['access_count'] = int(m.get('access_count', 0)) + 1
            elif int(m.get('access_count', 0)) == 0:
                m['access_count'] = 1
            m['last_access'] = now()
            m['rebuild_cost_ms'] = max(float(m.get('rebuild_cost_ms', 0)), float(rebuild_cost_ms or 0))
            total, _ = manifest_unique_size(manifest)
            m['size_bytes'] = int(total)
            atomic_write_json(_usage_meta_path(self.cache, key), m)

    def _candidate_rows_locked(self, manifests):
        rows = []
        for key, m in manifests.items():
            meta = read_usage_meta(self.cache, key)
            size, _ = manifest_unique_size(m)
            if size <= 0:
                size = meta.get('size_bytes', 0)
            score = value_density(meta.get('access_count', 0), meta.get('rebuild_cost_ms', 0), size)
            rows.append({
                'key': key,
                'manifest': m,
                'size': int(size),
                'use_count': int(meta.get('access_count', 0)),
                'rebuild_cost_ms': float(meta.get('rebuild_cost_ms', 0)),
                'score': score,
                'hot': int(meta.get('access_count', 0)) >= 2
            })
        rows.sort(key=lambda x: x['score'])
        return rows

    def _evict_key_locked(self, key, manifest, reason, extra=None):
        shas = manifest_shas(manifest)
        if _pinned(self.cache, key=key):
            return False, 0
        for s in shas:
            if _pinned(self.cache, sha=s):
                return False, 0
        size_est, _ = manifest_unique_size(manifest)
        meta = read_usage_meta(self.cache, key)
        self.cache.delete_pointers(key)
        self.cache.record_event(
            'eviction',
            key=key,
            reason=reason,
            value=value_density(meta.get('access_count', 0), meta.get('rebuild_cost_ms', 0), size_est),
            density=value_density(meta.get('access_count', 0), meta.get('rebuild_cost_ms', 0), size_est),
            occupancy_bytes=int(size_est),
            size_bytes=int(size_est),
            use_count=int(meta.get('access_count', 0)),
            rebuild_cost_ms=float(meta.get('rebuild_cost_ms', 0)),
            lease_basis='checked active key and object leases; none',
            detail=extra or {}
        )
        manifests2 = unique_manifests(self.cache)
        refs = set()
        for m in manifests2.values():
            refs.update(manifest_shas(m))
        freed = 0
        for s in shas:
            if s in refs:
                continue
            if _pinned(self.cache, sha=s):
                continue
            p = self.cache.object_path(s)
            if os.path.exists(p):
                try:
                    freed += os.path.getsize(p)
                    os.unlink(p)
                except OSError:
                    pass
        try:
            os.unlink(_usage_meta_path(self.cache, key))
        except OSError:
            pass
        return True, freed

    def _make_reservation(self, key, shas, nbytes):
        token = os.urandom(16).hex()
        p = os.path.join(self.cache.reservations_dir, token + '.json')
        d = {
            'token': token,
            'pid': os.getpid(),
            'key': key,
            'shas': sorted(set(shas)),
            'bytes': int(nbytes),
            'expires': now() + 120.0
        }
        atomic_write_json(p, d)
        return token, p

    def release_reservation(self, token):
        if not token:
            return
        p = os.path.join(self.cache.reservations_dir, token + '.json')
        try:
            os.unlink(p)
        except OSError:
            pass

    def reserve(self, key, obj_sizes, manifest_est, rebuild_cost_ms, new_total_size):
        cfg = self.cache.load_config()
        quota = int(cfg.get('quota_bytes') or 0)
        margin = int(cfg.get('margin_bytes') or 16384)
        recover = float(cfg.get('degraded_recover_ratio', 0.85))
        with FileLock(self.cache.gc_lock_path):
            with FileLock(self.cache.gov_lock_path):
                _cleanup_tmp_and_reservations(self.cache)
                _sweep_unreferenced_locked(self.cache)
                usage = dir_size(self.cache.root)
                reserved = sum(int(r.get('bytes', 0)) for r in _reservation_list(self.cache))
                state = self._read_gov_state()
                if state.get('degraded'):
                    if quota <= 0 or usage < quota * recover:
                        self.set_degraded(False, 'space_recovered')
                    else:
                        manifests = unique_manifests(self.cache)
                        rows = self._candidate_rows_locked(manifests)
                        target = quota * recover
                        for row in rows:
                            if usage < target:
                                break
                            if row['hot']:
                                continue
                            ok, freed = self._evict_key_locked(row['key'], row['manifest'], 'quota_recovery')
                            if ok:
                                usage = dir_size(self.cache.root)
                        if usage < quota * recover:
                            self.set_degraded(False, 'space_recovered_after_eviction')
                        else:
                            self.cache.record_event('admission_rejected', key=key, reason='degraded', usage=usage)
                            return None
                if quota <= 0:
                    all_shas = list(obj_sizes.keys())
                    token, p = self._make_reservation(key, all_shas, 0)
                    return {'token': token, 'missing': list(all_shas)}
                missing = []
                missing_bytes = 0
                for sha, size in obj_sizes.items():
                    if not os.path.exists(self.cache.object_path(sha)):
                        missing.append(sha)
                        missing_bytes += int(size)
                need = missing_bytes + int(manifest_est) + margin
                usage = dir_size(self.cache.root)
                reserved = sum(int(r.get('bytes', 0)) for r in _reservation_list(self.cache))
                if usage + reserved + need <= quota:
                    token, p = self._make_reservation(key, missing, missing_bytes + int(manifest_est))
                    return {'token': token, 'missing': missing}
                _sweep_unreferenced_locked(self.cache)
                usage = dir_size(self.cache.root)
                new_score = value_density(1, rebuild_cost_ms, new_total_size)
                manifests = unique_manifests(self.cache)
                rows = self._candidate_rows_locked(manifests)
                for row in rows:
                    if usage + reserved + need <= quota:
                        break
                    if row['hot'] and new_score <= row['score'] * 3.0:
                        continue
                    if row['score'] > new_score * 2.0:
                        continue
                    ok, freed = self._evict_key_locked(
                        row['key'], row['manifest'], 'admission_admission',
                        extra={'new_density': new_score, 'need_bytes': need}
                    )
                    if ok:
                        usage = dir_size(self.cache.root)
                if usage + reserved + need <= quota:
                    token, p = self._make_reservation(key, missing, missing_bytes + int(manifest_est))
                    return {'token': token, 'missing': missing}
                near_full = (usage + reserved) >= quota * 0.98
                if near_full:
                    self.set_degraded(True, 'quota_full')
                self.cache.record_event(
                    'admission_rejected', key=key, reason='quota', usage=usage,
                    reserved=reserved, need=need, new_density=new_score
                )
                return None

    def enforce_quota(self, cache=None):
        c = cache or self.cache
        cfg = c.load_config()
        quota = int(cfg.get('quota_bytes') or 0)
        recover = float(cfg.get('degraded_recover_ratio', 0.85))
        with FileLock(c.gc_lock_path):
            with FileLock(c.gov_lock_path):
                _cleanup_tmp_and_reservations(c)
                _sweep_unreferenced_locked(c)
                usage = dir_size(c.root)
                if quota > 0 and usage > quota:
                    manifests = unique_manifests(c)
                    rows = self._candidate_rows_locked(manifests)
                    for row in rows:
                        if usage <= quota:
                            break
                        if row['hot']:
                            continue
                        ok, freed = self._evict_key_locked(row['key'], row['manifest'], 'quota_enforce')
                        if ok:
                            usage = dir_size(c.root)
                    if usage > quota:
                        for row in self._candidate_rows_locked(unique_manifests(c)):
                            if usage <= quota:
                                break
                            ok, freed = self._evict_key_locked(row['key'], row['manifest'], 'quota_enforce_hot_last')
                            if ok:
                                usage = dir_size(c.root)
                if quota > 0 and usage >= quota * 0.98:
                    self.set_degraded(True, 'enforced_quota')
                elif quota <= 0 or usage < quota * recover:
                    self.set_degraded(False, 'space_recovered')
                c.record_event('disk_usage', usage=dir_size(c.root), quota=quota)
                return dir_size(c.root)


class RuntimeController:
    @staticmethod
    def _percentile(vals, p):
        if not vals:
            return 0.0
        s = sorted(vals)
        idx = int((len(s) - 1) * p)
        if idx < 0:
            idx = 0
        if idx >= len(s):
            idx = len(s) - 1
        return float(s[idx])

    @staticmethod
    def _read_state(cache):
        d = read_json(cache.controller_state_path, {})
        if not isinstance(d, dict):
            d = {}
        return d

    @staticmethod
    def _write_state(cache, d):
        atomic_write_json(cache.controller_state_path, d)

    @staticmethod
    def _copy_pointers(cache, route):
        try:
            shard_names = os.listdir(cache.shards_dir)
        except OSError:
            shard_names = []
        for sn in sorted(shard_names):
            d = os.path.join(cache.shards_dir, sn)
            if not os.path.isdir(d):
                continue
            try:
                files = sorted(os.listdir(d))
            except OSError:
                files = []
            for fn in files:
                if not fn.endswith('.json'):
                    continue
                key = fn[:-5]
                src = os.path.join(d, fn)
                tid = cache.shard_for(key, route)
                td = cache.shard_dir(tid)
                os.makedirs(td, exist_ok=True)
                dst = cache.pointer_path(key, tid)
                if os.path.exists(dst):
                    m = read_json(dst)
                    if cache._manifest_valid(m, key):
                        continue
                data = None
                try:
                    with open(src, 'rb') as f:
                        data = f.read()
                except OSError:
                    continue
                atomic_write_json_file_bytes(dst, data)

    @staticmethod
    def _cleanup_duplicates(cache, route):
        try:
            shard_names = os.listdir(cache.shards_dir)
        except OSError:
            shard_names = []
        for sn in sorted(shard_names):
            d = os.path.join(cache.shards_dir, sn)
            if not os.path.isdir(d):
                continue
            try:
                files = sorted(os.listdir(d))
            except OSError:
                files = []
            for fn in files:
                if not fn.endswith('.json'):
                    continue
                key = fn[:-5]
                tid = cache.shard_for(key, route)
                if str(tid) == str(sn):
                    continue
                target = cache.pointer_path(key, tid)
                if os.path.exists(target):
                    try:
                        os.unlink(os.path.join(d, fn))
                    except OSError:
                        pass
                else:
                    td = cache.shard_dir(tid)
                    os.makedirs(td, exist_ok=True)
                    try:
                        with open(os.path.join(d, fn), 'rb') as f:
                            data = f.read()
                        atomic_write_json_file_bytes(target, data)
                    except OSError:
                        pass

    @staticmethod
    def _finish_pending(cache, pending):
        target = pending['target']
        old = pending.get('old')
        current = cache.get_route()
        basis = pending.get('basis') or {}
        if int(current.get('version', 1)) < int(target.get('version', 1)):
            RuntimeController._copy_pointers(cache, target)
            maybe_crash('reshard_before_switch')
            with FileLock(cache.gc_lock_path):
                RuntimeController._copy_pointers(cache, target)
                for sh in target.get('shards', []):
                    os.makedirs(cache.shard_dir(sh['id']), exist_ok=True)
                cache.write_route(target)
                maybe_crash('reshard_after_switch')
                RuntimeController._cleanup_duplicates(cache, target)
        else:
            with FileLock(cache.gc_lock_path):
                RuntimeController._copy_pointers(cache, current)
                RuntimeController._cleanup_duplicates(cache, current)
        cache.record_event(
            'reshard', version=int(target.get('version', 0)),
            from_shards=len((old or {}).get('shards', [])),
            to_shards=len(target.get('shards', [])),
            basis=basis
        )
        cache.record_decision({
            'decision': 'reshard',
            'route_version': target.get('version'),
            'basis': basis
        })
        st = RuntimeController._read_state(cache)
        st['last_reshard_ts'] = now()
        st['last_reshard_version'] = target.get('version')
        RuntimeController._write_state(cache, st)
        try:
            os.unlink(cache.reshard_state_path)
        except OSError:
            pass

    @staticmethod
    def maybe_reshard(cache, force=False):
        try:
            lock_ctx = FileLock(cache.reshard_lock_path, timeout=0.0)
            with lock_ctx:
                pending = read_json(cache.reshard_state_path)
                if isinstance(pending, dict) and pending.get('target'):
                    RuntimeController._finish_pending(cache, pending)
                    return {'action': 'resumed'}
                cfg = cache.load_config()
                route = cache.get_route()
                max_shards = int(cfg.get('max_shards', 8))
                if len(route.get('shards', [])) >= max_shards:
                    return {'action': 'noop', 'reason': 'max_shards'}
                threshold = float(cfg.get('reshard_wait_ms', 1.0))
                window = int(cfg.get('reshard_window', 200))
                min_samples = int(cfg.get('reshard_min_samples', 6))
                cooldown = float(cfg.get('reshard_cooldown_s', 2.0))
                st = RuntimeController._read_state(cache)
                last_ts = float(st.get('last_reshard_ts', 0.0))
                if not force and last_ts and (now() - last_ts) < cooldown:
                    return {'action': 'noop', 'reason': 'cooldown'}
                events = read_jsonl(cache.events_path, tail_bytes=1024 * 1024)
                waits = []
                for e in events:
                    if e.get('type') != 'lock_wait':
                        continue
                    ts = float(e.get('ts', 0))
                    if last_ts and ts <= last_ts:
                        continue
                    waits.append(float(e.get('wait_ms', 0)))
                if window > 0 and len(waits) > window:
                    waits = waits[-window:]
                if len(waits) < min_samples:
                    return {'action': 'noop', 'reason': 'insufficient_samples', 'samples': len(waits)}
                p95 = RuntimeController._percentile(waits, 0.95)
                if p95 <= threshold:
                    return {'action': 'noop', 'reason': 'below_threshold', 'p95': p95, 'threshold': threshold}
                old = route
                shards = []
                next_id = max([int(x['id']) for x in old.get('shards', [])] + [-1]) + 1
                for sh in sorted(old.get('shards', []), key=lambda x: int(x['lo'])):
                    lo = int(sh['lo'])
                    hi = int(sh['hi'])
                    mid = (lo + hi) // 2
                    if mid <= lo or mid >= hi:
                        continue
                    shards.append({'id': int(sh['id']), 'lo': lo, 'hi': mid})
                    shards.append({'id': next_id, 'lo': mid, 'hi': hi})
                    next_id += 1
                if not shards:
                    return {'action': 'noop', 'reason': 'cannot_split'}
                target = {
                    'version': int(old.get('version', 1)) + 1,
                    'created': now(),
                    'shards': shards
                }
                basis = {
                    'p95_wait_ms': p95,
                    'threshold_ms': threshold,
                    'samples': len(waits),
                    'window': window,
                    'old_version': int(old.get('version', 1)),
                    'new_version': target['version']
                }
                pending2 = {'old': old, 'target': target, 'basis': basis, 'created': now()}
                atomic_write_json(cache.reshard_state_path, pending2)
                RuntimeController._finish_pending(cache, pending2)
                return {'action': 'reshard', 'target_version': target['version'], 'basis': basis}
        except TimeoutError:
            return {'action': 'busy'}
        except Exception as exc:
            return {'action': 'error', 'error': str(exc)}


def atomic_write_json_file_bytes(path, data):
    from .util import atomic_write_bytes
    atomic_write_bytes(path, data, mode=0o644)


def _percentile(vals, p):
    return RuntimeController._percentile(vals, p)
