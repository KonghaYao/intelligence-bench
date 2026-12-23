import os
import sys
import json
import time
import stat
import copy
import base64
import signal
import shutil
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor
from .core import Cache
from .util import (
    now, canonical, atomic_write_json, atomic_write_bytes, read_json,
    read_jsonl, dir_size, sha256_bytes, sha256_file, safe_rel, safe_join,
    append_jsonl
)
from .runtime import Governance, RuntimeController, unique_manifests, _percentile
from . import tools

BUILDER_SOURCE = '''import os
import sys
import time
import hashlib
import argparse


def feed(h, rel):
    full = os.path.join(os.getcwd(), rel)
    if os.path.isdir(full):
        for base, dirs, files in os.walk(full):
            dirs.sort()
            files.sort()
            for name in files:
                p = os.path.join(base, name)
                rr = os.path.relpath(p, os.getcwd()).replace(os.sep, '/')
                h.update(rr.encode())
                h.update(open(p, 'rb').read())
    else:
        h.update(rel.replace(os.sep, '/').encode())
        h.update(open(full, 'rb').read())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--seed', required=True)
    ap.add_argument('--size', type=int, required=True)
    ap.add_argument('--duration-ms', type=float, default=0.0)
    ap.add_argument('--outputs', nargs='+', required=True)
    ap.add_argument('--inputs', nargs='*', default=[])
    ap.add_argument('--mode', type=int, default=420)
    args = ap.parse_args()
    cp = os.environ.get('BUILD_COUNTER')
    if cp:
        fd = os.open(cp, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 420)
        try:
            os.write(fd, (args.seed + chr(10)).encode())
        finally:
            os.close(fd)
    if args.duration_ms and args.duration_ms > 0:
        time.sleep(args.duration_ms / 1000.0)
    h = hashlib.sha256()
    h.update(args.seed.encode())
    for rel in args.inputs:
        feed(h, rel)
    base = h.digest()
    for idx, out in enumerate(args.outputs):
        size_i = args.size if idx == 0 else max(1, args.size // 8)
        block = hashlib.sha256(args.seed.encode() + str(idx).encode() + base).digest()
        parent = os.path.dirname(out)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(out, 'wb') as f:
            remaining = size_i
            while remaining > 0:
                n = min(remaining, 65536)
                chunk = (block * ((n // 32) + 1))[:n]
                f.write(chunk)
                remaining -= len(chunk)
        os.chmod(out, args.mode & 0o777)


if __name__ == '__main__':
    main()
'''


def _encode_input(v):
    if isinstance(v, bytes):
        return v
    if isinstance(v, str):
        return v.encode('utf-8')
    if isinstance(v, dict):
        if 'base64' in v:
            return base64.b64decode(v.get('base64'))
        if 'content' in v:
            return str(v.get('content')).encode('utf-8')
    return str(v).encode('utf-8')


def _input_mode(v):
    if isinstance(v, dict) and 'mode' in v:
        m = v.get('mode')
        try:
            return int(m, 8) if isinstance(m, str) else int(m)
        except Exception:
            return 0o644
    return 0o644


def _parse_mode(v, default=0o644):
    if v is None:
        return default
    if isinstance(v, str):
        try:
            return int(v, 8)
        except Exception:
            return default
    return int(v)


def _normalize_outputs(v):
    if v is None:
        return ['out.bin']
    if isinstance(v, str):
        return [v]
    if isinstance(v, list):
        out = []
        for x in v:
            if isinstance(x, dict):
                out.append(str(x.get('path') or x.get('name')))
            else:
                out.append(str(x))
        return out
    return [str(v)]


def prepare_build(raw, idx, workdir):
    if isinstance(raw, str):
        raw = {'id': raw}
    b = dict(raw or {})
    bid = str(b.get('id') or b.get('name') or ('build_' + str(idx)))
    b['id'] = bid
    if isinstance(b.get('inputs'), dict):
        imap_raw = b.get('inputs')
    elif isinstance(b.get('files'), dict):
        imap_raw = b.get('files')
    elif isinstance(b.get('inputs'), list):
        src_contents = b.get('input_contents') or {}
        imap_raw = {}
        for p in b.get('inputs'):
            if isinstance(p, dict):
                pth = p.get('path') or p.get('name')
                imap_raw[str(pth)] = p.get('content', src_contents.get(str(pth), bid + ':' + str(pth)))
            else:
                imap_raw[str(p)] = src_contents.get(str(p), bid + ':' + str(p))
    elif isinstance(b.get('input_contents'), dict):
        imap_raw = dict(b.get('input_contents'))
    else:
        imap_raw = {'input.txt': 'input-' + bid}
    inputs = {}
    input_modes = {}
    for p, v in imap_raw.items():
        rp = safe_rel(p)
        inputs[rp] = _encode_input(v)
        input_modes[rp] = _input_mode(v)
    outputs = _normalize_outputs(b.get('outputs'))
    for o in outputs:
        safe_rel(o)
    size = int(b.get('size_bytes') or b.get('artifact_size') or b.get('artifact_bytes') or b.get('size') or 1024)
    duration = float(b.get('duration_ms') or b.get('command_ms') or b.get('delay_ms') or 10.0)
    rebuild = float(b.get('rebuild_cost_ms') or b.get('rebuild_cost') or duration)
    env = b.get('env') or {}
    if not isinstance(env, dict):
        env = {}
    toolchain = str(b.get('toolchain') or 'python3-stdlib')
    mode = _parse_mode(b.get('mode') or b.get('permissions') or (0o755 if b.get('executable') else 0o644))
    custom = b.get('command') is not None
    if not custom:
        inputs['builder.py'] = BUILDER_SOURCE.encode('utf-8')
        input_modes['builder.py'] = 0o644
        input_list = sorted(inputs.keys())
        command = [
            'python3', 'builder.py',
            '--seed', bid,
            '--size', str(size),
            '--duration-ms', str(duration),
            '--mode', str(mode),
            '--outputs'
        ] + outputs + ['--inputs'] + input_list
    else:
        command = b.get('command')
    spec = {
        'command': command,
        'inputs': sorted(inputs.keys()),
        'outputs': outputs,
        'env': {str(k): str(v) for k, v in env.items()},
        'toolchain': toolchain,
        'rebuild_cost_ms': rebuild
    }
    if b.get('shell') is not None:
        spec['shell'] = bool(b.get('shell'))
    specs_dir = os.path.join(workdir, 'specs')
    os.makedirs(specs_dir, exist_ok=True)
    sh = sha256_bytes(canonical(spec).encode('utf-8'))[:16]
    spec_path = os.path.join(specs_dir, sh + '.json')
    if not os.path.exists(spec_path):
        atomic_write_json(spec_path, spec)
    b['_spec'] = spec
    b['_spec_path'] = spec_path
    b['_inputs'] = inputs
    b['_input_modes'] = input_modes
    b['_outputs'] = outputs
    b['_generated'] = not custom
    return b


def write_workspace(workspace, build):
    os.makedirs(workspace, exist_ok=True)
    for rel, data in build.get('_inputs', {}).items():
        p = safe_join(workspace, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'wb') as f:
            f.write(data)
        try:
            os.chmod(p, build.get('_input_modes', {}).get(rel, 0o644))
        except OSError:
            pass


def inline_env(base, extra):
    env = dict(base)
    env.update(extra)
    return env


def _invoke_once(cache_dir, workspace, spec_path, v1, counter_path, fault, kill_after_ms, pkg_parent):
    env = os.environ.copy()
    old_pp = env.get('PYTHONPATH', '')
    env['PYTHONPATH'] = pkg_parent + ((os.pathsep + old_pp) if old_pp else '')
    env['BUILD_COUNTER'] = counter_path
    if fault:
        env['CACHECTL_KILL_AT'] = str(fault)
    else:
        env.pop('CACHECTL_KILL_AT', None)
    args = [
        sys.executable, '-m', 'cachectl', 'run',
        '--cache', cache_dir, '--workspace', workspace, '--spec', spec_path
    ]
    if v1:
        args.append('--v1')
    proc = subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env, start_new_session=True
    )
    killed = False
    try:
        if kill_after_ms is not None:
            try:
                out, err = proc.communicate(timeout=float(kill_after_ms) / 1000.0)
            except subprocess.TimeoutExpired:
                killed = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    proc.kill()
                out, err = proc.communicate()
        else:
            out, err = proc.communicate()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        return -1, '', 'invoke error'
    return proc.returncode, out or '', err or ''


def _parse_result(out):
    lines = []
    for line in out.splitlines():
        if line.strip().startswith('{'):
            lines.append(line)
    if not lines:
        return None
    try:
        return json.loads(lines[-1])
    except Exception:
        return None


def _output_snapshot(workspace, outputs):
    rows = []
    for rel in outputs:
        p = safe_join(workspace, rel)
        if not os.path.isfile(p):
            return None
        st = os.stat(p)
        rows.append([rel, int(st.st_size), stat.S_IMODE(st.st_mode), sha256_file(p)])
    return rows


def _validate_outputs(workspace, build, expected, lock, failures, label):
    snap = _output_snapshot(workspace, build.get('_outputs') or [])
    if snap is None:
        with lock:
            failures.append(label + ': missing outputs')
        return False
    key = build.get('id')
    with lock:
        if key not in expected:
            expected[key] = snap
            return True
        ref = expected[key]
        if ref != snap:
            failures.append(label + ': output mismatch')
            return False
    return True


def _run_request(req, cache_dir, ws_root, spec_counter, v1, pkg_parent, seq_state, expected, failures, validate=True, on_seq=None):
    build = req['build']
    with seq_state[0]:
        seq = seq_state[1]
        seq_state[1] += 1
    if on_seq is not None:
        on_seq(seq)
    if req.get('workspace'):
        ws_name = safe_rel(req.get('workspace'))
    elif build.get('workspaces'):
        arr = build.get('workspaces')
        ws_name = safe_rel(arr[seq % len(arr)])
    elif build.get('same_workspace') or req.get('same_workspace'):
        ws_name = 'shared_' + build.get('id')
    else:
        ws_name = build.get('id') + '_w_' + str(seq)
    workspace = os.path.join(ws_root, ws_name)
    write_workspace(workspace, build)
    fault = req.get('kill_at') or req.get('fault')
    kill_after = req.get('kill_after_ms')
    counter_path = spec_counter
    rc, out, err = _invoke_once(cache_dir, workspace, build['_spec_path'], v1, counter_path, fault, kill_after, pkg_parent)
    injected = bool(fault or kill_after)
    if rc != 0 and injected:
        rc, out, err = _invoke_once(cache_dir, workspace, build['_spec_path'], v1, counter_path, None, None, pkg_parent)
    if rc != 0:
        with failures[1]:
            failures[0].append('builder failed ' + build.get('id') + ' rc=' + str(rc) + ' ' + (err or '')[-500:])
        return {'ok': False, 'hit': False, 'executed': False}
    res = _parse_result(out)
    if res is None:
        with failures[1]:
            failures[0].append('builder returned no JSON ' + build.get('id'))
        return {'ok': False, 'hit': False, 'executed': False}
    if validate:
        _validate_outputs(workspace, build, expected, failures[1], failures[0], build.get('id') + ':' + str(seq))
    return {'ok': True, 'hit': bool(res.get('hit')), 'executed': bool(res.get('executed')), 'result': res, 'workspace': workspace}


def _apply_config(cache, scenario):
    values = {}
    direct_map = {
        'quota_bytes': 'quota_bytes', 'quota': 'quota_bytes', 'disk_quota_bytes': 'quota_bytes',
        'cache_quota_bytes': 'quota_bytes',
        'max_shards': 'max_shards',
        'reshard_wait_ms': 'reshard_wait_ms', 'reshard_threshold_ms': 'reshard_wait_ms',
        'lock_wait_threshold_ms': 'reshard_wait_ms', 'contention_threshold_ms': 'reshard_wait_ms',
        'reshard_cooldown_s': 'reshard_cooldown_s',
        'reshard_cooldown_ms': 'reshard_cooldown_s',
        'cooldown_ms': 'reshard_cooldown_s', 'cooldown_seconds': 'reshard_cooldown_s',
        'reshard_min_samples': 'reshard_min_samples',
        'lease_ttl_s': 'lease_ttl_s', 'lease_ttl_ms': 'lease_ttl_s',
        'singleflight_wait_s': 'singleflight_wait_s',
        'singleflight_wait_ms': 'singleflight_wait_s',
        'lease_timeout_ms': 'lease_ttl_s', 'lock_lease_ms': 'lease_ttl_s',
        'lock_timeout_ms': 'lease_ttl_s', 'singleflight_timeout_ms': 'singleflight_wait_s'
    }
    srcs = []
    if isinstance(scenario.get('controller'), dict):
        srcs.append(scenario.get('controller'))
    if isinstance(scenario.get('cache_config'), dict):
        srcs.append(scenario.get('cache_config'))
    srcs.append(scenario)
    for src in srcs:
        for k, dst in direct_map.items():
            if k in src and src[k] is not None:
                v = src[k]
                if k in ('lease_ttl_ms', 'singleflight_wait_ms', 'reshard_cooldown_ms',
                         'cooldown_ms', 'lease_timeout_ms', 'lock_lease_ms',
                         'lock_timeout_ms', 'singleflight_timeout_ms'):
                    v = float(v) / 1000.0
                if dst == 'quota_bytes' or dst in ('max_shards', 'reshard_min_samples'):
                    v = int(v)
                elif dst in ('reshard_wait_ms', 'reshard_cooldown_s', 'lease_ttl_s', 'singleflight_wait_s'):
                    v = float(v)
                values[dst] = v
    if values:
        cache.update_config(values)
    if 'quota_bytes' in values:
        Governance(cache).enforce_quota()


def _quota_value(src):
    for k in ('quota_bytes', 'quota', 'disk_quota_bytes'):
        if k in src and src[k] is not None:
            return int(src[k])
    return None


def _corrupt_object(cache, act):
    sha = act.get('sha') or act.get('object')
    if not sha and act.get('key'):
        m, sid, p = cache.find_manifest(act.get('key'))
        if m and m.get('outputs'):
            idx = int(act.get('index', 0))
            sha = m['outputs'][idx % len(m['outputs'])].get('sha256')
    if not sha:
        for base, dirs, files in os.walk(cache.objects_dir):
            dirs.sort()
            files.sort()
            if files:
                sha = files[0]
                break
    if not sha:
        return {'action': 'corrupt', 'ok': False}
    p = cache.object_path(sha)
    if not os.path.isfile(p):
        return {'action': 'corrupt', 'ok': False, 'sha': sha}
    mode = str(act.get('mode') or act.get('kind') or 'flip')
    try:
        os.chmod(p, 0o644)
    except OSError:
        pass
    if mode in ('truncate', 'truncated'):
        size = os.path.getsize(p)
        new_size = int(act.get('size', max(0, size // 2)))
        with open(p, 'r+b') as f:
            f.truncate(new_size)
            f.flush()
            os.fsync(f.fileno())
    else:
        size = os.path.getsize(p)
        if size <= 0:
            return {'action': 'corrupt', 'ok': False, 'sha': sha}
        offset = int(act.get('offset', size // 2))
        offset = max(0, min(size - 1, offset))
        with open(p, 'r+b') as f:
            f.seek(offset)
            b = f.read(1)
            f.seek(offset)
            f.write(bytes([b[0] ^ 1]))
            f.flush()
            os.fsync(f.fileno())
    return {'action': 'corrupt', 'ok': True, 'sha': sha, 'mode': mode}


def _run_cli_action(args, fault, pkg_parent):
    env = os.environ.copy()
    old_pp = env.get('PYTHONPATH', '')
    env['PYTHONPATH'] = pkg_parent + ((os.pathsep + old_pp) if old_pp else '')
    if fault:
        env['CACHECTL_KILL_AT'] = str(fault)
    else:
        env.pop('CACHECTL_KILL_AT', None)
    proc = subprocess.run([sys.executable, '-m', 'cachectl'] + args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0 and fault:
        env.pop('CACHECTL_KILL_AT', None)
        proc = subprocess.run([sys.executable, '-m', 'cachectl'] + args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return proc.returncode


def _run_action(cache, workdir, act, pkg_parent):
    if isinstance(act, str):
        act = {'type': act}
    if not isinstance(act, dict):
        return None
    typ = str(act.get('type') or act.get('action') or '')
    fault = act.get('fault') or act.get('kill_at')
    if typ in ('set_quota', 'quota'):
        q = int(act.get('value') if 'value' in act else act.get('quota_bytes', 0))
        cache.update_config({'quota_bytes': q})
        Governance(cache).enforce_quota()
        return {'action': 'set_quota', 'quota_bytes': q}
    if typ in ('corrupt', 'flip', 'truncate'):
        if typ in ('flip', 'truncate') and not act.get('mode'):
            act = dict(act)
            act['mode'] = typ
        return _corrupt_object(cache, act)
    if typ in ('sleep',):
        time.sleep(float(act.get('seconds') or 0.0))
        return {'action': 'sleep'}
    if typ in ('gc', 'verify', 'migrate', 'rebalance'):
        if typ == 'gc':
            args = ['gc', '--cache', cache.root]
        elif typ == 'verify':
            args = ['verify', '--cache', cache.root]
        elif typ == 'migrate':
            args = ['migrate', '--cache', cache.root, '--to', '2']
        else:
            args = ['route', '--cache', cache.root, 'rebalance']
        if fault:
            rc = _run_cli_action(args, fault, pkg_parent)
            return {'action': typ, 'returncode': rc, 'fault': fault}
        if typ == 'gc':
            return tools.gc_cache(cache.root)
        if typ == 'verify':
            return tools.verify_cache(cache.root)
        if typ == 'migrate':
            return tools.migrate_cache(cache.root, 2)
        return tools.route_rebalance(cache.root)
    return {'action': typ, 'error': 'unknown'}


def _normalize_build_registry(scenario, phase, workdir):
    registry = {}
    raw = scenario.get('builds')
    if isinstance(raw, dict):
        if 'id' in raw or 'command' in raw or 'outputs' in raw or 'size' in raw:
            items = [raw]
        else:
            items = []
            for k, v in raw.items():
                x = dict(v) if isinstance(v, dict) else {'id': k}
                x.setdefault('id', k)
                items.append(x)
    elif isinstance(raw, list):
        items = raw
    else:
        items = []
    for i, x in enumerate(items):
        b = prepare_build(x, i, workdir)
        registry[b['id']] = b
    phase_raw = phase.get('builds') if isinstance(phase, dict) else None
    if isinstance(phase_raw, list):
        for x in phase_raw:
            if isinstance(x, dict) and ('command' in x or 'size' in x or 'outputs' in x or 'duration_ms' in x):
                b = prepare_build(x, len(registry), workdir)
                registry[b['id']] = b
    return registry


def _queue_for_phase(scenario, phase, registry, workdir):
    queue = []
    if isinstance(phase.get('access_pattern'), list):
        for item in phase.get('access_pattern'):
            if isinstance(item, str) and item in registry:
                queue.append({'build': registry[item]})
            elif isinstance(item, dict):
                bid = item.get('id') or item.get('build')
                if bid in registry:
                    q = dict(item)
                    q['build'] = registry[bid]
                    queue.append(q)
        return queue
    if isinstance(phase.get('requests'), list):
        for item in phase.get('requests'):
            if isinstance(item, str):
                if item in registry:
                    queue.append({'build': registry[item]})
            elif isinstance(item, dict):
                bid = item.get('build') or item.get('ref') or item.get('id')
                if bid in registry and not ('size' in item or 'command' in item or 'duration_ms' in item):
                    q = dict(item)
                    q['build'] = registry[bid]
                    rep = int(item.get('repeat', 1) or 1)
                    for _ in range(rep):
                        queue.append(dict(q))
                else:
                    merged = dict(item)
                    if bid in registry:
                        for kk, vv in registry[bid].items():
                            if kk not in merged:
                                merged[kk] = vv
                    b = prepare_build(merged, len(queue), workdir)
                    reg_id = b['id']
                    registry[reg_id] = b
                    queue.append({'build': b})
        return queue
    raw = phase.get('builds')
    if raw is None:
        raw = scenario.get('builds')
    items = []
    if raw is None:
        for k in sorted(registry.keys()):
            items.append(registry[k])
    elif isinstance(raw, str):
        if raw in registry:
            items.append(registry[raw])
    elif isinstance(raw, list):
        for x in raw:
            if isinstance(x, str) and x in registry:
                items.append(registry[x])
            elif isinstance(x, dict):
                if x.get('id') in registry and not ('command' in x or 'size' in x or 'outputs' in x):
                    base = registry[x.get('id')]
                    items.append(base)
                else:
                    b = prepare_build(x, len(registry), workdir)
                    registry[b['id']] = b
                    items.append(b)
    elif isinstance(raw, dict):
        if raw.get('id') in registry and not ('command' in raw or 'size' in raw):
            items.append(registry[raw.get('id')])
        else:
            for k in sorted(raw.keys()):
                if k in registry:
                    items.append(registry[k])
    if not items:
        items = [registry[k] for k in sorted(registry.keys())]
    counts = phase.get('counts') or phase.get('access') or phase.get('weights')
    repeat = phase.get('repeat') or phase.get('repeats') or phase.get('iterations') or phase.get('count') or scenario.get('repeat') or 1
    if isinstance(counts, dict):
        max_n = max([int(v) for v in counts.values()] + [0])
        for r in range(max_n):
            for b in items:
                if r < int(counts.get(b.get('id'), 0)):
                    queue.append({'build': b})
    else:
        n = int(repeat)
        for r in range(n):
            for b in items:
                queue.append({'build': b})
    return queue


def _apply_kills(queue, phase):
    specs = []
    for key in ('kills', 'kill', 'kill_points', 'faults', 'fault'):
        if key in phase and phase[key] is not None:
            v = phase[key]
            specs.extend(v if isinstance(v, list) else [v])
    for i, sp in enumerate(specs):
        if isinstance(sp, str):
            idx = i
            at = sp
            after = None
        elif isinstance(sp, dict):
            idx = int(sp.get('request', sp.get('index', i)))
            at = sp.get('at') or sp.get('point') or sp.get('fault')
            after = sp.get('after_ms') or sp.get('kill_after_ms')
        else:
            continue
        if queue:
            idx = idx % len(queue)
            if at:
                queue[idx]['kill_at'] = at
            if after is not None:
                queue[idx]['kill_after_ms'] = after


def _quota_timers(cache, changes):
    timers = []
    if not isinstance(changes, list):
        return timers
    for ch in changes:
        if not isinstance(ch, dict):
            continue
        if 'after_ms' not in ch and 'at_ms' not in ch:
            continue
        delay = float(ch.get('after_ms') or ch.get('at_ms') or 0.0) / 1000.0
        q = ch.get('quota_bytes', ch.get('quota'))
        if q is None:
            continue
        def set_q(val=q):
            try:
                cache.update_config({'quota_bytes': int(val)})
                Governance(cache).enforce_quota()
            except Exception:
                pass
        t = threading.Timer(delay, set_q)
        t.daemon = True
        t.start()
        timers.append(t)
    return timers


def _request_quota_plan(scenario, phase):
    entries = []
    for src in (scenario, phase):
        if not isinstance(src, dict):
            continue
        for key in ('quota_changes', 'quota_schedule'):
            raw = src.get(key)
            if not isinstance(raw, list):
                continue
            for ch in raw:
                if not isinstance(ch, dict):
                    continue
                if 'after_ms' in ch or 'at_ms' in ch:
                    continue
                q = ch.get('quota_bytes', ch.get('quota'))
                idx = ch.get('after_requests', ch.get('at'))
                if q is None or idx is None:
                    continue
                try:
                    entries.append((int(idx), int(q)))
                except Exception:
                    continue
    entries.sort()
    return entries


def _shard_share(cache):
    route = cache.get_route()
    counts = {str(sh['id']): 0 for sh in route.get('shards', [])}
    manifests = unique_manifests(cache)
    for key in manifests.keys():
        sid = str(cache.shard_for(key, route))
        if sid not in counts:
            counts[sid] = 0
        counts[sid] += 1
    total = sum(counts.values())
    if total == 0:
        return {k: 0.0 for k in sorted(counts.keys())}
    return {k: counts[k] / float(total) for k in sorted(counts.keys())}


def run_replay(scenario_path, workdir):
    workdir = os.path.abspath(workdir)
    os.makedirs(workdir, exist_ok=True)
    scenario = read_json(scenario_path)
    if not isinstance(scenario, dict):
        raise ValueError('invalid scenario JSON')
    cache_dir = scenario.get('cache_dir') or scenario.get('cache')
    if cache_dir:
        cache_dir = cache_dir if os.path.isabs(cache_dir) else os.path.join(workdir, cache_dir)
    else:
        cache_dir = os.path.join(workdir, 'cache')
    cache = Cache(cache_dir)
    _apply_config(cache, scenario)
    try:
        start_event_count = len(read_jsonl(cache.events_path))
    except Exception:
        start_event_count = 0
    v1_cache = os.path.join(workdir, 'v1_cache')
    ws_v2 = os.path.join(workdir, 'ws')
    ws_v1 = os.path.join(workdir, 'v1_ws')
    counter_v2 = os.path.join(workdir, 'exec_v2.log')
    counter_v1 = os.path.join(workdir, 'exec_v1.log')
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    seq_lock = threading.Lock()
    seq_state = [seq_lock, 0]
    v1_seq_state = [threading.Lock(), 0]
    expected = {}
    failures = [[], threading.Lock()]
    phases = scenario.get('phases')
    if not isinstance(phases, list) or not phases:
        phases = [scenario]
    baseline_groups = []
    disk_peak = [0]
    stop_sampler = threading.Event()
    def sampler():
        while not stop_sampler.wait(0.02):
            try:
                sz = dir_size(cache_dir)
                if sz > disk_peak[0]:
                    disk_peak[0] = sz
            except Exception:
                pass
    sampler_thread = threading.Thread(target=sampler, daemon=True)
    sampler_thread.start()
    try:
        for phase in phases:
            if not isinstance(phase, dict):
                continue
            qv = _quota_value(phase)
            if qv is not None:
                cache.update_config({'quota_bytes': qv})
                Governance(cache).enforce_quota()
            actions = phase.get('actions')
            if actions is not None:
                acts = actions if isinstance(actions, list) else [actions]
                for act in acts:
                    _run_action(cache, workdir, act, pkg_parent)
            registry = _normalize_build_registry(scenario, phase, workdir)
            if not registry and phase.get('requests'):
                registry = {}
            queue = _queue_for_phase(scenario, phase, registry, workdir)
            _apply_kills(queue, phase)
            conc = int(phase.get('parallel') or phase.get('concurrency') or scenario.get('parallel') or 1)
            conc = max(1, conc)
            timers = _quota_timers(cache, phase.get('quota_changes') or phase.get('quota_schedule'))
            request_quota_plan = [
                {'threshold': th, 'quota': qv, 'applied': False}
                for th, qv in _request_quota_plan(scenario, phase)
            ]
            quota_apply_lock = threading.Lock()

            def apply_request_quota(seq_index):
                if not request_quota_plan:
                    return
                due = []
                with quota_apply_lock:
                    for item in request_quota_plan:
                        if not item['applied'] and seq_index >= item['threshold']:
                            item['applied'] = True
                            due.append(item['quota'])
                for qval in due:
                    try:
                        cache.update_config({'quota_bytes': int(qval)})
                        Governance(cache).enforce_quota()
                    except Exception:
                        pass
            bg_done = threading.Event()
            bg_thread = None
            if phase.get('gc_concurrent') or phase.get('concurrent_gc'):
                def bg_gc():
                    time.sleep(0.01)
                    try:
                        tools.gc_cache(cache.root)
                    except Exception:
                        pass
                    bg_done.set()
                bg_thread = threading.Thread(target=bg_gc, daemon=True)
                bg_thread.start()
            results = []
            if queue:
                def task(item):
                    return _run_request(item, cache_dir, ws_v2, counter_v2, False, pkg_parent, seq_state, expected, failures, True, on_seq=apply_request_quota)
                with ThreadPoolExecutor(max_workers=conc) as ex:
                    futs = [ex.submit(task, q) for q in queue]
                    for fu in futs:
                        try:
                            results.append(fu.result())
                        except Exception as exc:
                            with failures[1]:
                                failures[0].append('request exception: ' + str(exc))
                baseline_groups.append((copy.copy(queue), conc))
            for t in timers:
                t.cancel()
            if phase.get('after_actions') is not None:
                aa = phase.get('after_actions')
                for act in (aa if isinstance(aa, list) else [aa]):
                    _run_action(cache, workdir, act, pkg_parent)
            if phase.get('gc') is True:
                tools.gc_cache(cache.root)
            if phase.get('verify') is True:
                tools.verify_cache(cache.root)
            sz = dir_size(cache_dir)
            if sz > disk_peak[0]:
                disk_peak[0] = sz
        RuntimeController.maybe_reshard(cache)
    finally:
        stop_sampler.set()
        try:
            sampler_thread.join(timeout=0.3)
        except Exception:
            pass
    baseline_hits = 0
    baseline_total = 0
    for queue, conc in baseline_groups:
        if not queue:
            continue
        expected_v1 = {}
        fail_v1 = [[], threading.Lock()]
        def v1task(item):
            return _run_request(item, v1_cache, ws_v1, counter_v1, True, pkg_parent, v1_seq_state, expected_v1, fail_v1, False)
        with ThreadPoolExecutor(max_workers=conc) as ex:
            futs = [ex.submit(v1task, q) for q in queue]
            for fu in futs:
                try:
                    r = fu.result()
                    if r.get('ok'):
                        baseline_total += 1
                        if r.get('hit'):
                            baseline_hits += 1
                except Exception:
                    pass
    events = read_jsonl(cache.events_path)[start_event_count:]
    hits = sum(1 for e in events if e.get('type') == 'request_result' and e.get('outcome') == 'hit')
    misses = sum(1 for e in events if e.get('type') == 'request_result' and e.get('outcome') == 'miss')
    total = hits + misses
    executions = sum(1 for e in events if e.get('type') == 'build_executed')
    waits = [float(e.get('wait_ms', 0)) for e in events if e.get('type') == 'lock_wait']
    route = cache.get_route()
    reshard_versions = sorted(set(int(e.get('version', 0)) for e in events if e.get('type') == 'reshard'))
    last_reshard_ts = 0.0
    for e in events:
        if e.get('type') == 'reshard':
            last_reshard_ts = max(last_reshard_ts, float(e.get('ts', 0)))
    if reshard_versions and last_reshard_ts:
        waits_post = [float(e.get('wait_ms', 0)) for e in events if e.get('type') == 'lock_wait' and float(e.get('ts', 0)) >= last_reshard_ts]
        if waits_post:
            waits = waits_post
    p95 = _percentile(waits[-500:], 0.95) if waits else 0.0
    evictions = sum(1 for e in events if e.get('type') == 'eviction')
    corruptions = sum(1 for e in events if e.get('type') == 'corruption')
    migration_resumes = sum(1 for e in events if e.get('type') == 'migration_resume')
    for e in events:
        try:
            sz = int(e.get('usage', 0))
            if sz > disk_peak[0]:
                disk_peak[0] = sz
        except Exception:
            pass
    final_sz = dir_size(cache_dir)
    if final_sz > disk_peak[0]:
        disk_peak[0] = final_sz
    hit_ratio = hits / float(total) if total else 0.0
    baseline_ratio = baseline_hits / float(baseline_total) if baseline_total else 0.0
    summary = {
        'hit_ratio': hit_ratio,
        'baseline_hit_ratio': baseline_ratio,
        'executions': executions,
        'lock_wait_p95_ms': p95,
        'shard_share': _shard_share(cache),
        'reshard_events': len(reshard_versions),
        'eviction_events': evictions,
        'disk_peak_bytes': int(disk_peak[0]),
        'corruptions_detected': corruptions,
        'migration_resume_count': migration_resumes,
        'route_version': int(route.get('version', 1)),
        'shard_count': len(route.get('shards', [])),
        'cache_dir': cache_dir,
        'total_requests': total,
        'hits': hits,
        'misses': misses,
        'failures': failures[0],
        'baseline_total': baseline_total,
        'baseline_hits': baseline_hits,
        'usage_bytes': final_sz
    }
    atomic_write_json(os.path.join(workdir, 'summary.json'), summary)
    try:
        append_jsonl(os.path.join(cache.metrics_dir, 'runtime.jsonl'), {
            'ts': now(),
            'hit_ratio': hit_ratio,
            'baseline_hit_ratio': baseline_ratio,
            'executions': executions,
            'lock_wait_p95_ms': p95,
            'disk_peak_bytes': int(disk_peak[0]),
            'eviction_events': evictions,
            'corruptions_detected': corruptions,
            'migration_resume_count': migration_resumes,
            'reshard_events': len(reshard_versions),
            'route_version': int(route.get('version', 1)),
            'shard_share': _shard_share(cache),
            'usage_bytes': final_sz
        })
    except Exception:
        pass
    return summary
