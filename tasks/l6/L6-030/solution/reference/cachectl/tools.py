import os
import time
import json
import stat
import shutil
import tarfile
from .core import Cache
from .util import (
    now, canonical, atomic_write_json, atomic_copy, read_json, read_jsonl,
    dir_size, quarantine_file, maybe_crash, safe_rel, safe_join, sha256_file,
    sha256_bytes, pid_alive, FileLock
)
from .runtime import (
    Governance, RuntimeController, unique_manifests, manifest_shas,
    _object_files, _active_lease_objects_and_keys, _pinned,
    _cleanup_tmp_and_reservations, reservation_shas
)


def gc_cache(cache_root):
    cache = Cache(cache_root)
    removed_objects = 0
    removed_bytes = 0
    removed_tmp = 0
    removed_leases = 0
    bad_pointers = 0
    with FileLock(cache.gc_lock_path):
        _cleanup_tmp_and_reservations(cache)
        try:
            for fn in os.listdir(cache.leases_dir):
                if not fn.endswith('.json'):
                    continue
                p = os.path.join(cache.leases_dir, fn)
                d = read_json(p)
                dead = True
                if isinstance(d, dict):
                    try:
                        if float(d.get('expires', 0)) > now() and (d.get('pid') is None or pid_alive(d.get('pid'))):
                            dead = False
                    except Exception:
                        dead = True
                if dead:
                    try:
                        os.unlink(p)
                        removed_leases += 1
                    except OSError:
                        pass
        except OSError:
            pass
        try:
            for fn in os.listdir(cache.tmp_dir):
                p = os.path.join(cache.tmp_dir, fn)
                try:
                    if os.path.isfile(p):
                        os.unlink(p)
                        removed_tmp += 1
                except OSError:
                    pass
        except OSError:
            pass
        manifests = {}
        try:
            shard_names = os.listdir(cache.shards_dir)
        except OSError:
            shard_names = []
        for sn in sorted(shard_names):
            d = os.path.join(cache.shards_dir, sn)
            if not os.path.isdir(d):
                continue
            for fn in sorted(os.listdir(d)):
                if not fn.endswith('.json'):
                    continue
                key = fn[:-5]
                p = os.path.join(d, fn)
                m = read_json(p)
                if not cache._manifest_valid(m, key):
                    quarantine_file(cache.root, 'manifests', p, name=key + '.json')
                    cache.record_event('corruption', kind='manifest', key=key)
                    bad_pointers += 1
                    continue
                if key not in manifests:
                    manifests[key] = m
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
        first = True
        for p in _object_files(cache):
            sha = os.path.basename(p)
            if sha in refs or _pinned(cache, sha=sha):
                continue
            try:
                sz = os.path.getsize(p)
                os.unlink(p)
                removed_objects += 1
                removed_bytes += sz
                if first:
                    first = False
                    maybe_crash('gc_mid')
            except OSError:
                pass
        route = cache.get_route()
        RuntimeController._copy_pointers(cache, route)
        RuntimeController._cleanup_duplicates(cache, route)
    result = {
        'ok': True,
        'removed_objects': removed_objects,
        'removed_bytes': removed_bytes,
        'removed_tmp': removed_tmp,
        'removed_expired_leases': removed_leases,
        'bad_pointers': bad_pointers,
        'usage_after': dir_size(cache.root)
    }
    cache.record_event('gc', **result)
    return result


def _check_v1_backup(cache):
    d = os.path.join(cache.root, 'v1_backup')
    issues = []
    if not os.path.isdir(d):
        return issues
    for fn in sorted(os.listdir(d)):
        if not fn.endswith('.tar'):
            continue
        p = os.path.join(d, fn)
        try:
            with tarfile.open(p, 'r:*') as tf:
                for mem in tf.getmembers():
                    if mem.isfile():
                        f = tf.extractfile(mem)
                        if f is None:
                            raise ValueError('unreadable')
                        left = mem.size
                        while left > 0:
                            b = f.read(min(1024 * 1024, left))
                            if not b:
                                raise ValueError('truncated')
                            left -= len(b)
        except Exception as e:
            issues.append({'file': fn, 'error': str(e)})
    return issues


def verify_cache(cache_root):
    cache = Cache(cache_root)
    issues = []
    affected_keys = set()
    checked_shas = set()
    object_count = 0
    manifest_count = 0
    with FileLock(cache.gc_lock_path):
        manifests = {}
        try:
            shard_names = os.listdir(cache.shards_dir)
        except OSError:
            shard_names = []
        for sn in sorted(shard_names):
            d = os.path.join(cache.shards_dir, sn)
            if not os.path.isdir(d):
                continue
            for fn in sorted(os.listdir(d)):
                if not fn.endswith('.json'):
                    continue
                key = fn[:-5]
                p = os.path.join(d, fn)
                m = read_json(p)
                if not cache._manifest_valid(m, key):
                    quarantine_file(cache.root, 'manifests', p, name=key + '.json')
                    cache.record_event('corruption', kind='manifest', key=key)
                    issues.append({'kind': 'manifest', 'key': key})
                    continue
                if key not in manifests:
                    manifests[key] = m
        manifest_count = len(manifests)
        for key, m in manifests.items():
            for sha in manifest_shas(m):
                if sha in checked_shas:
                    continue
                checked_shas.add(sha)
                object_count += 1
                p = cache.object_path(sha)
                if not os.path.isfile(p):
                    cache.record_event('corruption', kind='missing_object', sha256=sha, key=key)
                    issues.append({'kind': 'missing_object', 'sha256': sha, 'key': key})
                    affected_keys.add(key)
                    continue
                if not cache.verify_object(sha):
                    cache.quarantine_object(sha, key=key)
                    issues.append({'kind': 'corrupt_object', 'sha256': sha, 'key': key})
                    affected_keys.add(key)
        for key in affected_keys:
            cache.invalidate_key(key)
        if affected_keys:
            cache.record_event('verify_repaired', keys=len(affected_keys))
    v1_issues = _check_v1_backup(cache)
    ok = len([x for x in issues if x.get('kind') in ('manifest', 'missing_object', 'corrupt_object')]) == 0
    result = {
        'ok': ok,
        'manifests_checked': manifest_count,
        'objects_checked': object_count,
        'issues': issues,
        'v1_backup_issues': v1_issues,
        'usage': dir_size(cache.root)
    }
    cache.record_event('verify', ok=ok, issue_count=len(issues))
    return result


def _backup_file(cache, src, name):
    d = os.path.join(cache.root, 'v1_backup')
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, name)
    if not os.path.exists(dst):
        atomic_copy(src, dst)
        try:
            os.chmod(dst, 0o444)
        except OSError:
            pass
    return dst


def _find_sidecar(dirs, key, cache):
    for d in dirs:
        p = os.path.join(d, key + '.json')
        if os.path.isfile(p):
            x = read_json(p)
            if isinstance(x, dict):
                return x
    return None


def _tar_entries(tar_path):
    outputs = []
    meta = None
    with tarfile.open(tar_path, 'r:*') as tf:
        members = tf.getmembers()
        for mem in members:
            if mem.isdir():
                continue
            if not mem.isfile():
                raise ValueError('non regular tar member')
            rel = safe_rel(mem.name)
            f = tf.extractfile(mem)
            if f is None:
                raise ValueError('unreadable tar member')
            data = f.read()
            if len(data) != int(mem.size):
                raise ValueError('truncated tar member')
            if rel == '.cachectl-meta.json':
                try:
                    meta = json.loads(data.decode('utf-8'))
                except Exception:
                    raise ValueError('bad metadata')
                continue
            outputs.append({
                'path': rel,
                'size': len(data),
                'mode': int(mem.mode) & 0o777,
                'data': data
            })
    if not outputs:
        raise ValueError('no outputs in tar')
    return outputs, meta


def _legacy_logical_key(v1_key):
    return sha256_bytes(('legacy-v1:' + v1_key).encode('utf-8'))


def migrate_cache(cache_root, to_version=2):
    if int(to_version) != 2:
        raise ValueError('only migration to version 2 is supported')
    root = os.path.abspath(cache_root)
    cache = Cache(root)
    state_path = cache.migration_state_path
    state = read_json(state_path)
    if isinstance(state, dict) and state.get('completed'):
        return {
            'ok': True,
            'noop': True,
            'completed': True,
            'entries': state.get('entries', {}),
            'resume_count': int(state.get('resume_count', 0))
        }
    resumed = isinstance(state, dict) and not state.get('completed', False)
    if not isinstance(state, dict):
        state = {'schema': 1, 'completed': False, 'entries': {}, 'resume_count': 0}
    if resumed:
        state['resume_count'] = int(state.get('resume_count', 0)) + 1
        cache.record_event('migration_resume', count=state['resume_count'])
    atomic_write_json(state_path, state)
    candidates = []
    seen = set()
    scan_dirs = [root, os.path.join(root, 'entries'), os.path.join(root, 'v1'), os.path.join(root, 'v1_backup')]
    for d in scan_dirs:
        if not os.path.isdir(d):
            continue
        try:
            names = sorted(os.listdir(d))
        except OSError:
            names = []
        for fn in names:
            if not fn.endswith('.tar'):
                continue
            p = os.path.join(d, fn)
            if not os.path.isfile(p):
                continue
            key = fn[:-4]
            if key in seen:
                continue
            seen.add(key)
            candidates.append((key, p, d))
    done_count = 0
    corrupt_count = 0
    for v1_key, tar_path, parent in candidates:
        entries = state.get('entries', {})
        if v1_key in entries and entries[v1_key].get('status') in ('done', 'corrupt'):
            continue
        backup_tar = _backup_file(cache, tar_path, os.path.basename(tar_path))
        sidecar = _find_sidecar([parent, root, os.path.join(root, 'entries'), os.path.join(root, 'v1')], v1_key, cache)
        if sidecar:
            sp = os.path.join(parent, v1_key + '.json')
            if os.path.isfile(sp):
                _backup_file(cache, sp, os.path.basename(sp))
        try:
            if sidecar and sidecar.get('tar_sha256'):
                if sha256_file(tar_path) != sidecar.get('tar_sha256'):
                    raise ValueError('tar digest mismatch')
            outputs, inner_meta = _tar_entries(tar_path)
            meta = sidecar or inner_meta or {}
            logical_key = None
            if meta.get('command') is not None and meta.get('workspace') and meta.get('input_digest'):
                from .keying import compute_logical_key
                logical_key, _ = compute_logical_key(
                    meta.get('command'), meta.get('workspace'), [],
                    meta.get('toolchain') or '', meta.get('env') or {},
                    input_digest_override=meta.get('input_digest')
                )
            if not logical_key:
                logical_key = _legacy_logical_key(v1_key)
            out_records = []
            for o in outputs:
                sha = sha256_bytes(o['data'])
                cache.put_object_bytes(o['data'], sha)
                out_records.append({
                    'path': o['path'],
                    'size': int(o['size']),
                    'mode': int(o['mode']),
                    'sha256': sha
                })
            out_records.sort(key=lambda x: x['path'])
            manifest = {
                'schema': 2,
                'key': logical_key,
                'created': 0,
                'source': 'v1_migration',
                'rebuild_cost_ms': float(meta.get('rebuild_cost_ms') or 0.0),
                'toolchain': str(meta.get('toolchain') or ''),
                'outputs': out_records
            }
            existing, sid, p = cache.find_manifest(logical_key)
            if existing is None:
                route = cache.get_route()
                tid = cache.shard_for(logical_key, route)
                cache.write_pointer(logical_key, manifest, tid)
            compat_path = os.path.join(cache.compat_dir, v1_key + '.json')
            atomic_write_json(compat_path, {
                'v1_key': v1_key,
                'logical_key': logical_key,
                'schema': 1
            })
            state.setdefault('entries', {})[v1_key] = {
                'status': 'done',
                'logical_key': logical_key,
                'objects': [o['sha256'] for o in out_records]
            }
            atomic_write_json(state_path, state)
            done_count += 1
            cache.record_event('migration_entry', v1_key=v1_key, status='done', logical_key=logical_key)
            maybe_crash('migrate_mid')
        except Exception as exc:
            qdir = os.path.join(cache.root, 'quarantine', 'v1')
            os.makedirs(qdir, exist_ok=True)
            qdst = os.path.join(qdir, v1_key + '.tar')
            if not os.path.exists(qdst):
                atomic_copy(tar_path, qdst)
            state.setdefault('entries', {})[v1_key] = {
                'status': 'corrupt',
                'error': str(exc)
            }
            atomic_write_json(state_path, state)
            corrupt_count += 1
            cache.record_event('migration_entry', v1_key=v1_key, status='corrupt', error=str(exc))
    state['completed'] = True
    state['completed_at'] = now()
    atomic_write_json(state_path, state)
    return {
        'ok': True,
        'noop': False,
        'completed': True,
        'migrated': done_count,
        'corrupt': corrupt_count,
        'entries': state.get('entries', {}),
        'resume_count': int(state.get('resume_count', 0)),
        'v1_backup': os.path.join(cache.root, 'v1_backup')
    }


def route_show(cache_root):
    cache = Cache(cache_root)
    route = cache.get_route()
    decisions = read_jsonl(cache.decisions_path, tail_bytes=256 * 1024)
    return {'route': route, 'decisions': decisions[-50:]}


def route_rebalance(cache_root):
    cache = Cache(cache_root)
    return RuntimeController.maybe_reshard(cache, force=True)


def cache_stats(cache_root):
    cache = Cache(cache_root)
    events = read_jsonl(cache.events_path)
    hits = sum(1 for e in events if e.get('type') == 'request_result' and e.get('outcome') == 'hit')
    misses = sum(1 for e in events if e.get('type') == 'request_result' and e.get('outcome') == 'miss')
    executions = sum(1 for e in events if e.get('type') == 'build_executed')
    evictions = sum(1 for e in events if e.get('type') == 'eviction')
    corruptions = sum(1 for e in events if e.get('type') == 'corruption')
    waits = [float(e.get('wait_ms', 0)) for e in events if e.get('type') == 'lock_wait']
    waits.sort()
    p95 = waits[int((len(waits) - 1) * 0.95)] if waits else 0.0
    return {
        'cache': cache.root,
        'route_version': cache.get_route().get('version', 1),
        'shards': len(cache.get_route().get('shards', [])),
        'hits': hits,
        'misses': misses,
        'hit_ratio': (hits / float(hits + misses)) if (hits + misses) else 0.0,
        'executions': executions,
        'lock_wait_p95_ms': p95,
        'eviction_events': evictions,
        'corruptions_detected': corruptions,
        'usage_bytes': dir_size(cache.root)
    }
