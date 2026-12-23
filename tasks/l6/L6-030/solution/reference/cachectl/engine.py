import os
import sys
import time
import json
import stat
import shutil
import tempfile
import tarfile
import subprocess
from .core import Cache, CorruptObject, MissingObject
from .keying import compute_logical_key, input_digest, normalize_inputs, v1_key_candidates
from .util import (
    now, canonical, atomic_write_json, atomic_write_bytes, read_json,
    maybe_crash, safe_rel, safe_join, sha256_file, sha256_bytes, FileLock
)
from .runtime import Governance, RuntimeController, manifest_shas


def _prepare_build_dir(workspace, inputs, prefix):
    parent = os.path.dirname(os.path.abspath(workspace)) or '.'
    os.makedirs(parent, exist_ok=True)
    build_dir = tempfile.mkdtemp(prefix=prefix, dir=parent)
    for rel in normalize_inputs(inputs):
        src = safe_join(workspace, rel)
        dst = safe_join(build_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.isdir(src):
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
    return build_dir


def _run_command(spec, cwd):
    cmd = spec.get('command')
    if cmd is None:
        raise ValueError('spec command missing')
    env = os.environ.copy()
    for k, v in (spec.get('env') or {}).items():
        env[str(k)] = str(v)
    shell = bool(spec.get('shell')) if 'shell' in spec else isinstance(cmd, str)
    proc = subprocess.run(cmd, cwd=cwd, env=env, shell=shell, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        msg = proc.stderr.decode('utf-8', errors='replace') if isinstance(proc.stderr, bytes) else str(proc.stderr)
        raise RuntimeError('build command failed: ' + msg)
    return proc.returncode


def _collect_outputs(build_dir, outputs):
    records = []
    for out in outputs:
        rel = safe_rel(out)
        full = safe_join(build_dir, rel)
        if not os.path.exists(full):
            raise FileNotFoundError('declared output missing: ' + rel)
        st = os.lstat(full)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('output is not a regular file: ' + rel)
        h = sha256_file(full)
        records.append({
            'path': rel,
            'size': int(st.st_size),
            'mode': int(stat.S_IMODE(st.st_mode)),
            'sha256': h
        })
    records.sort(key=lambda x: x['path'])
    return records


def _publish_from_root(src_root, rels, dst_root):
    os.makedirs(dst_root, exist_ok=True)
    for rel in rels:
        r = safe_rel(rel)
        src = safe_join(src_root, r)
        if not os.path.isfile(src):
            raise FileNotFoundError('staged output missing: ' + r)
        dst = safe_join(dst_root, r)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            os.replace(src, dst)
        except OSError:
            parent = os.path.dirname(dst) or '.'
            tmp = os.path.join(parent, '.cachectl-pub-' + str(os.getpid()) + '-' + os.urandom(4).hex())
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)
            try:
                os.unlink(src)
            except OSError:
                pass


def _stage_dir_for(workspace, kind):
    parent = os.path.dirname(os.path.abspath(workspace)) or '.'
    os.makedirs(parent, exist_ok=True)
    base = os.path.basename(os.path.abspath(workspace)) or 'ws'
    return tempfile.mkdtemp(prefix='.' + base + '.cachectl-' + kind + '-', dir=parent)


def try_restore(cache, manifest, workspace, key):
    outputs = manifest.get('outputs') or []
    shas = manifest_shas(manifest)
    start = time.perf_counter()
    lease = None
    stage = None
    try:
        with FileLock(cache.gc_lock_path, shared=True):
            lease = cache.create_read_lease([key], shas)
        stage = _stage_dir_for(workspace, 'restore')
        for o in outputs:
            rel = safe_rel(o.get('path'))
            dest = safe_join(stage, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            cache.read_object_to_file(o.get('sha256'), dest)
            if os.path.getsize(dest) != int(o.get('size', 0)):
                cache.quarantine_object(o.get('sha256'), key=key)
                raise CorruptObject(o.get('sha256'))
            os.chmod(dest, int(o.get('mode', 0o644)) & 0o777)
        maybe_crash('restore_staged')
        rels = [o.get('path') for o in outputs]
        for i, rel in enumerate(rels):
            _publish_from_root(stage, [rel], workspace)
            if i == 0:
                maybe_crash('restore_mid')
        elapsed = (time.perf_counter() - start) * 1000.0
        cache.record_event('read', key=key, read_ms=elapsed, bytes=sum(int(o.get('size', 0)) for o in outputs), outcome='hit')
        return True, None
    except (CorruptObject, MissingObject) as exc:
        cache.invalidate_key(key)
        return False, str(exc)
    except Exception as exc:
        cache.invalidate_key(key)
        return False, str(exc)
    finally:
        if lease is not None:
            lease.release()
        if stage and os.path.exists(stage):
            shutil.rmtree(stage, ignore_errors=True)


def commit_records(cache, key, build_dir, records, spec, lease_token):
    rebuild_cost = float(spec.get('rebuild_cost_ms') or 0.0)
    total_output_size = sum(int(r.get('size', 0)) for r in records)
    manifest = {
        'schema': 2,
        'key': key,
        'created': now(),
        'rebuild_cost_ms': rebuild_cost,
        'toolchain': str(spec.get('toolchain') or ''),
        'outputs': records
    }
    obj_sizes = {}
    src_for = {}
    for r in records:
        sha = r['sha256']
        obj_sizes[sha] = int(r['size'])
        src_for[sha] = safe_join(build_dir, r['path'])
    manifest_bytes = canonical(manifest).encode('utf-8')
    gov = Governance(cache)
    reservation = gov.reserve(key, obj_sizes, len(manifest_bytes) + 1024, rebuild_cost, total_output_size)
    if reservation is None:
        return {'cached': False, 'reason': 'quota_or_degraded'}
    token = reservation.get('token')
    reserved_missing = set(reservation.get('missing') or [])
    try:
        with FileLock(cache.key_lock_path(key)):
            if lease_token is not None:
                if not cache.valid_write_lease(key, lease_token):
                    cache.record_event('late_commit_rejected', key=key)
                    return {'cached': False, 'reason': 'stale_token'}
            else:
                if cache.has_live_write_lease(key):
                    cache.record_event('late_commit_rejected', key=key, reason='active_other_lease')
                    return {'cached': False, 'reason': 'active_other_lease'}
            with FileLock(cache.gc_lock_path, shared=True):
                existing, sid, p = cache.find_manifest(key)
                if existing is not None:
                    return {'cached': True, 'reason': 'existing', 'manifest': existing}
                todo = []
                for sha, src in src_for.items():
                    if not os.path.exists(cache.object_path(sha)):
                        todo.append(sha)
                for sha in todo:
                    cache.put_object_from_file(src_for[sha], sha)
                route = cache.get_route()
                target_sid = cache.shard_for(key, route)
                wait_start = time.perf_counter()
                with FileLock(cache.shard_lock_path(target_sid)) as sl:
                    waited = (time.perf_counter() - wait_start) * 1000.0
                    if waited > 0.05:
                        cache.record_event('lock_wait', kind='shard', key=key, shard=target_sid, wait_ms=waited)
                    existing2, sid2, p2 = cache.find_manifest(key)
                    if existing2 is not None:
                        return {'cached': True, 'reason': 'existing_race', 'manifest': existing2}
                    cache.write_pointer(key, manifest, target_sid)
        gov.update_usage(key, manifest, rebuild_cost, hit=False)
        cache.record_event(
            'commit', key=key, bytes=total_output_size,
            objects=len(obj_sizes), shard=cache.shard_for(key),
            usage=__import__('cachectl.util', fromlist=['dir_size']).dir_size(cache.root)
        )
        return {'cached': True, 'reason': 'committed', 'manifest': manifest}
    finally:
        gov.release_reservation(token)


def find_compat_manifest(cache, workspace, command):
    for cand in v1_key_candidates(workspace, command):
        p = os.path.join(cache.compat_dir, cand + '.json')
        d = read_json(p)
        if not isinstance(d, dict):
            continue
        target = d.get('logical_key') or d.get('key')
        if not target:
            continue
        m, sid, pp = cache.find_manifest(target)
        if m is not None:
            return target, m
    return None, None


def run_cache(spec, workspace, cache_root):
    cache = Cache(cache_root)
    workspace = os.path.abspath(workspace)
    os.makedirs(workspace, exist_ok=True)
    command = spec.get('command')
    inputs = spec.get('inputs') or []
    outputs = spec.get('outputs') or []
    env_decl = spec.get('env') or {}
    toolchain = spec.get('toolchain') or ''
    rebuild_cost = float(spec.get('rebuild_cost_ms') or 0.0)
    key, idig = compute_logical_key(command, workspace, inputs, toolchain, env_decl)
    m, sid, p = cache.find_manifest(key)
    if m is not None:
        ok, err = try_restore(cache, m, workspace, key)
        if ok:
            Governance(cache).update_usage(key, m, rebuild_cost, hit=True)
            cache.record_event('request_result', key=key, outcome='hit', executed=False)
            RuntimeController.maybe_reshard(cache)
            return {'hit': True, 'executed': False, 'key': key}
    compat_key, cm = find_compat_manifest(cache, workspace, command)
    if cm is not None:
        ok, err = try_restore(cache, cm, workspace, compat_key)
        if ok:
            Governance(cache).update_usage(compat_key, cm, rebuild_cost, hit=True)
            cache.record_event('request_result', key=key, compat_key=compat_key, outcome='hit', executed=False)
            RuntimeController.maybe_reshard(cache)
            return {'hit': True, 'executed': False, 'key': key, 'compat_key': compat_key}
    lease = cache.acquire_write_lease(key)
    lease_token = lease.token if lease is not None else None
    try:
        m2, sid2, p2 = cache.find_manifest(key)
        if m2 is not None:
            ok, err = try_restore(cache, m2, workspace, key)
            if ok:
                Governance(cache).update_usage(key, m2, rebuild_cost, hit=True)
                cache.record_event('request_result', key=key, outcome='hit', executed=False)
                return {'hit': True, 'executed': False, 'key': key}
        build_dir = _prepare_build_dir(workspace, inputs, '.cachectl-build-')
        try:
            cache.record_event('build_executed', key=key)
            _run_command(spec, build_dir)
            records = _collect_outputs(build_dir, outputs)
            commit_res = commit_records(cache, key, build_dir, records, spec, lease_token)
            _publish_from_root(build_dir, outputs, workspace)
        finally:
            shutil.rmtree(build_dir, ignore_errors=True)
        cache.record_event('request_result', key=key, outcome='miss', executed=True, cached=bool(commit_res.get('cached')))
        RuntimeController.maybe_reshard(cache)
        return {'hit': False, 'executed': True, 'key': key, 'cached': bool(commit_res.get('cached'))}
    finally:
        if lease is not None:
            lease.release()


def _v1_restore(cache_root, key, workspace):
    tar_path = os.path.join(cache_root, key + '.tar')
    if not os.path.isfile(tar_path):
        return False
    stage = _stage_dir_for(workspace, 'v1restore')
    try:
        with tarfile.open(tar_path, 'r:*') as tf:
            members = tf.getmembers()
            rels = []
            for mem in members:
                if mem.isdir():
                    continue
                if not mem.isfile():
                    raise ValueError('non regular tar member')
                rel = safe_rel(mem.name)
                dest = safe_join(stage, rel)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                f = tf.extractfile(mem)
                if f is None:
                    raise ValueError('tar member unreadable')
                with open(dest, 'wb') as out:
                    shutil.copyfileobj(f, out)
                os.chmod(dest, int(mem.mode) & 0o777)
                rels.append(rel)
        _publish_from_root(stage, rels, workspace)
        return True
    except Exception:
        return False
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _create_v1_tar(cache_root, key, build_dir, outputs, sidecar):
    os.makedirs(cache_root, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.v1tar-', dir=cache_root)
    os.close(fd)
    try:
        with tarfile.open(tmp, 'w') as tf:
            for out in outputs:
                rel = safe_rel(out)
                full = safe_join(build_dir, rel)
                st = os.stat(full)
                ti = tarfile.TarInfo(name=rel)
                ti.size = st.st_size
                ti.mode = stat.S_IMODE(st.st_mode)
                ti.mtime = 0
                with open(full, 'rb') as f:
                    tf.addfile(ti, f)
        with open(tmp, 'rb+') as f:
            f.flush()
            os.fsync(f.fileno())
        maybe_crash('object_temp_ready')
        os.replace(tmp, os.path.join(cache_root, key + '.tar'))
        atomic_write_json(os.path.join(cache_root, key + '.json'), sidecar)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def run_v1(spec, workspace, cache_root):
    workspace = os.path.abspath(workspace)
    os.makedirs(workspace, exist_ok=True)
    os.makedirs(cache_root, exist_ok=True)
    command = spec.get('command')
    inputs = spec.get('inputs') or []
    outputs = spec.get('outputs') or []
    idig = input_digest(workspace, inputs)
    key = v1_key_candidates(workspace, command)[0]
    tar_path = os.path.join(cache_root, key + '.tar')
    if os.path.isfile(tar_path) and _v1_restore(cache_root, key, workspace):
        return {'hit': True, 'executed': False, 'v1_key': key}
    lock_path = os.path.join(cache_root, key + '.lock')
    with FileLock(lock_path):
        if os.path.isfile(tar_path) and _v1_restore(cache_root, key, workspace):
            return {'hit': True, 'executed': False, 'v1_key': key}
        build_dir = _prepare_build_dir(workspace, inputs, '.cachectl-v1build-')
        try:
            _run_command(spec, build_dir)
            sidecar = {
                'v1_key': key,
                'workspace': workspace,
                'command': command,
                'input_digest': idig,
                'toolchain': str(spec.get('toolchain') or ''),
                'env': spec.get('env') or {},
                'rebuild_cost_ms': float(spec.get('rebuild_cost_ms') or 0.0)
            }
            _create_v1_tar(cache_root, key, build_dir, outputs, sidecar)
            _publish_from_root(build_dir, outputs, workspace)
        finally:
            shutil.rmtree(build_dir, ignore_errors=True)
    return {'hit': False, 'executed': True, 'v1_key': key}
