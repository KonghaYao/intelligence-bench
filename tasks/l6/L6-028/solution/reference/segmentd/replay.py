import os
import sys
import json
import time
import shutil
import signal
import subprocess
from .util import ensure_dir, atomic_write_json, read_jsonl, store_size
from .config import ensure_config, update_config, load_config
from .manifest import load_manifest
from .metrics import query_overview, merge_summary, disk_transition_count
from .errors import SegmentDError

PY = sys.executable
STORE_SIZE_DEFAULT = 100 * 1024 * 1024

def _run(args, env=None, timeout=180):
    cmd = [PY, '-m', 'segmentd'] + list(args)
    return subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)

def _run_text(cp):
    try:
        return (cp.stdout or b'').decode('utf-8', 'replace')
    except Exception:
        return ''

def _generate_docs(n, prefix='doc', include_category=True):
    docs = []
    for i in range(int(n)):
        doc_id = '%s-%06d' % (prefix, i + 1)
        rec = {
            'doc_id': doc_id,
            'text': 'alpha beta gamma common Straße 文档 %d' % (i + 1),
        }
        if include_category:
            rec['category'] = 'cat-%d' % (i % 3)
        docs.append(rec)
    return docs

def _write_jsonl(path, rows):
    ensure_dir(os.path.dirname(path))
    with open(path, 'w', encoding='utf-8') as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + '\n')

def _normalize_faults(sc):
    raw = sc.get('faults')
    if raw is None:
        raw = sc.get('crash_points', [])
    if isinstance(raw, str):
        raw = [raw]
    if isinstance(raw, dict):
        raw = [raw]
    batch_faults = {}
    maint_faults = []
    migrate_fault = bool(sc.get('migration_fault') or sc.get('migration_interrupt') or sc.get('interrupt_migration'))
    seq = 0
    for item in (raw or []):
        if isinstance(item, str):
            st = item
            if st in ('migration', 'migration_batch', 'backfill'):
                migrate_fault = True
            elif st in ('maintain', 'maintenance'):
                maint_faults.append({'batch': None, 'stage': 'gc'})
            elif st in ('gc', 'reclaim') and sc.get('fault_target') == 'maintain':
                maint_faults.append({'batch': None, 'stage': st})
            else:
                batch_faults[seq] = st
                seq += 1
        elif isinstance(item, dict):
            st = item.get('stage') or item.get('point') or item.get('fault') or item.get('type') or 'segment_write'
            if st == 'sigkill':
                st = item.get('stage') or 'segment_write'
            b = item.get('batch')
            if b is None:
                b = item.get('after_batch', item.get('index'))
            op = item.get('op') or item.get('target')
            if st.startswith('migration') or st == 'backfill':
                migrate_fault = True
            elif op in ('maintain', 'maintenance') or st in ('maintain', 'maintenance'):
                maint_faults.append({'batch': b, 'stage': item.get('gc_stage') or st if st not in ('maintain', 'maintenance') else 'gc'})
            elif b is not None:
                batch_faults[int(b)] = st
            else:
                batch_faults[seq] = st
                seq += 1
    return batch_faults, maint_faults, migrate_fault

def _new_doc_op(doc_id, idx, category=None):
    op = {
        'doc_id': doc_id,
        'text': 'alpha beta updated %s Straße 文档 %d' % (doc_id, idx),
    }
    if category is not None:
        op['category'] = category
    return op

def _make_batch_ops(batch, idx, doc_ids, prefix='gen'):
    if isinstance(batch, list):
        return batch
    if not isinstance(batch, dict):
        return []
    for key in ('operations', 'ops', 'documents', 'docs'):
        if isinstance(batch.get(key), list):
            return batch.get(key)
    if 'doc_id' in batch or 'id' in batch:
        return [batch]
    gen = batch.get('generate')
    if gen is None and any(k in batch for k in ('add', 'new', 'update', 'delete')):
        gen = batch
    if isinstance(gen, dict):
        add_n = int(gen.get('add', gen.get('new', 0)))
        upd_n = int(gen.get('update', 0))
        del_n = int(gen.get('delete', 0))
        p = gen.get('prefix', prefix + str(idx))
        cat = gen.get('category')
        ops = []
        existing = sorted(doc_ids)
        for j in range(add_n):
            doc_id = '%s-add-%03d-%05d' % (p, idx, j + 1)
            ops.append(_new_doc_op(doc_id, j, category=cat))
        for j in range(upd_n):
            if not existing:
                break
            doc_id = existing[(idx * 7 + j) % len(existing)]
            ops.append(_new_doc_op(doc_id, 1000 + j, category=cat))
        for j in range(del_n):
            if not existing:
                break
            doc_id = existing[(idx * 11 + j * 3) % len(existing)]
            ops.append({'op': 'delete', 'doc_id': doc_id})
        return ops
    if 'count' in batch:
        n = int(batch.get('count', 0))
        pr = batch.get('prefix', prefix + str(idx))
        return [_new_doc_op('%s-%03d-%05d' % (pr, idx, j + 1), j, category=batch.get('category')) for j in range(n)]
    return []

def _update_doc_set(doc_ids, ops):
    for op in ops:
        if not isinstance(op, dict):
            continue
        doc_id = op.get('doc_id') if op.get('doc_id') is not None else op.get('id')
        if doc_id is None:
            continue
        doc_id = str(doc_id)
        action = str(op.get('op') or op.get('action') or '').lower()
        if bool(op.get('deleted')) or action in ('delete', 'del', 'remove'):
            doc_ids.discard(doc_id)
        else:
            doc_ids.add(doc_id)

def _set_limit(store, limit):
    update_config(store, {'disk_limit_bytes': int(limit)})

def _default_release_limit(store):
    return max(100 * 1024 * 1024, store_size(store) * 4 + 1024 * 1024)

def _apply_disk_event(store, event, release_default=None):
    if not isinstance(event, dict):
        return 'none'
    action = str(event.get('action') or event.get('type') or 'set').lower()
    limit = event.get('limit', event.get('limit_bytes', event.get('bytes', event.get('disk_limit_bytes'))))
    if action in ('release', 'recover', 'restore') or limit is None and action == 'release':
        _set_limit(store, int(event.get('release_limit_bytes') or release_default or _default_release_limit(store)))
        return 'release'
    if limit is not None:
        _set_limit(store, int(limit))
        return 'set'
    return 'none'

def run_replay(scenario_path, workdir):
    scenario_path = os.path.abspath(scenario_path)
    workdir = os.path.abspath(workdir)
    ensure_dir(workdir)
    with open(scenario_path, 'r', encoding='utf-8') as f:
        sc = json.load(f)
    store = os.path.join(workdir, 'store')
    shutil.rmtree(store, ignore_errors=True)
    for name in ('summary.json',):
        p = os.path.join(workdir, name)
        if os.path.exists(p):
            try:
                os.unlink(p)
            except Exception:
                pass
    migration_interrupt = bool(sc.get('migration_interrupt') or sc.get('interrupt_migration'))
    v1_mode = bool(sc.get('v1') or str(sc.get('format', '')).lower() in ('1', 'v1') or str(sc.get('initial_format', '')).lower() in ('1', 'v1'))
    if migration_interrupt and sc.get('migrate', True) and sc.get('v1') is not False:
        v1_mode = True
    docs_spec = sc.get('documents')
    if isinstance(docs_spec, list):
        docs = docs_spec
    elif isinstance(docs_spec, int):
        docs = _generate_docs(docs_spec, include_category=not v1_mode)
    else:
        n = sc.get('initial_documents', sc.get('initial_docs', sc.get('corpus_size', sc.get('documents_count', 100))))
        docs = _generate_docs(int(n), prefix=sc.get('doc_prefix', 'doc'), include_category=(not v1_mode) and sc.get('include_category', True))
    corpus = os.path.join(workdir, 'corpus.jsonl')
    _write_jsonl(corpus, docs)
    cp = _run(['build', '--store', store, '--input', corpus, '--format', '1' if v1_mode else '2'])
    if cp.returncode != 0:
        raise SegmentDError('REPLAY_BUILD_FAILED', _run_text(cp.stderr))
    tuning = {}
    for key in (
        'merge_budget_bytes', 'merge_cooldown_seconds', 'small_segment_threshold',
        'small_segment_docs', 'small_segment_bytes', 'tombstone_ratio_threshold',
        'segment_tombstone_ratio_threshold', 'max_segments_per_merge',
        'max_merges_per_round', 'max_segments_before_merge', 'disk_pressure_ratio',
        'disk_emergency_ratio', 'disk_recover_ratio', 'reader_lease_ttl_seconds',
        'write_amplification_limit', 'latency_threshold_ms'
    ):
        if key in sc:
            tuning[key] = sc[key]
    if 'max_merge_bytes' in sc:
        tuning['merge_budget_bytes'] = sc['max_merge_bytes']
    if 'cooldown_seconds' in sc:
        tuning['merge_cooldown_seconds'] = sc['cooldown_seconds']
    if isinstance(sc.get('config'), dict):
        tuning.update(sc.get('config'))
    if sc.get('disk_limit_bytes') is not None:
        tuning['disk_limit_bytes'] = int(sc.get('disk_limit_bytes'))
    if tuning:
        ensure_config(store, overrides=tuning)
    else:
        ensure_config(store)
    doc_ids = set()
    for d in docs:
        if isinstance(d, dict):
            did = d.get('doc_id') if d.get('doc_id') is not None else d.get('id')
            if did is not None:
                doc_ids.add(str(did))
    batch_faults, maint_faults, migrate_fault = _normalize_faults(sc)
    qworkers = int(sc.get('query_workers', sc.get('query_concurrency', sc.get('concurrency', 2))))
    qinterval = float(sc.get('query_interval', sc.get('interval', 0.02)))
    qduration = float(sc.get('query_duration', 120.0))
    qquery = str(sc.get('query', 'alpha'))
    qfilters = sc.get('filters') or []
    procs = []
    for i in range(max(0, qworkers)):
        cmd = [PY, '-m', 'segmentd', 'search', '--store', store, '--watch', '--duration', str(qduration), '--interval', str(qinterval), '--query', qquery]
        for flt in qfilters:
            if isinstance(flt, dict):
                k = flt.get('field') or flt.get('key')
                v = flt.get('value')
                if k is not None and v is not None:
                    cmd.extend(['--filter', str(k) + '=' + str(v)])
            else:
                cmd.extend(['--filter', str(flt)])
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=os.environ.copy())
            procs.append(p)
        except Exception:
            pass
    time.sleep(float(sc.get('query_warmup', 0.25)))
    counters = {'verify_ok': True, 'crashes': 0, 'ingest_rejected': 0}
    def do_verify():
        cpv = _run(['verify', '--store', store])
        if cpv.returncode != 0:
            counters['verify_ok'] = False
        return cpv.returncode == 0
    migration_enabled = v1_mode and bool(sc.get('migrate', True))
    if migration_enabled:
        if migrate_fault:
            env = os.environ.copy()
            env['SEGMENTD_FAULT_POINT'] = 'migration'
            cp_m = _run(['migrate', '--store', store, '--to', '2'], env=env)
            if cp_m.returncode < 0 or cp_m.returncode in (137, 9):
                counters['crashes'] += 1
                do_verify()
        cp_m2 = _run(['migrate', '--store', store, '--to', '2'])
        if cp_m2.returncode != 0:
            raise SegmentDError('REPLAY_MIGRATE_FAILED', _run_text(cp_m2.stderr))
        if sc.get('migrate_twice', True):
            _run(['migrate', '--store', store, '--to', '2'])
        do_verify()
    m0 = load_manifest(store, recover=True)
    segments_before = len(m0.get('segments', [])) if m0 is not None else (1 if v1_mode else 0)
    batches = sc.get('batches')
    if batches is None:
        batches = sc.get('write_batches')
    if batches is None:
        batches = sc.get('writes')
    if batches is None:
        batches = sc.get('ingest_batches')
    if batches is None and sc.get('batch') is not None:
        batches = [sc.get('batch')]
    if batches is None:
        batches = []
    if isinstance(batches, dict):
        batches = [batches]
    batch_dir = os.path.join(workdir, 'batches')
    ensure_dir(batch_dir)
    disk_events = sc.get('disk_events') or sc.get('disk_faults') or sc.get('quota_events') or []
    if isinstance(disk_events, dict):
        disk_events = [disk_events]
    before_events = []
    after_events = {}
    for ev in disk_events:
        if not isinstance(ev, dict):
            continue
        idx = ev.get('after_batch', ev.get('batch', ev.get('at_batch')))
        if idx is None:
            before_events.append(ev)
        else:
            after_events.setdefault(int(idx), []).append(ev)
    for ev in before_events:
        _apply_disk_event(store, ev)
        _run(['maintain', '--store', store, '--gc-only'])
    if sc.get('disk_pressure') or sc.get('disk_quota_bytes') is not None:
        quota = sc.get('disk_quota_bytes')
        if quota is None:
            quota = sc.get('disk_limit_bytes')
        if quota is not None:
            _set_limit(store, int(quota))
        if sc.get('disk_pressure'):
            cur_size = max(1, int(store_size(store)))
            configured = int(quota) if quota is not None else cur_size
            trigger = max(1, min(configured, max(1, int(cur_size * 0.5))))
            _set_limit(store, trigger)
            _run(['maintain', '--store', store, '--gc-only'])
            # ensure a pressure transition is recorded even if no maintenance work ran
            try:
                from .pressure import update_pressure
                update_pressure(store, reason='replay-disk-pressure')
            except Exception:
                pass
    maintain_fault_used = [False]
    def do_maintain(extra=None, fault_stage=None):
        args = ['maintain', '--store', store]
        if extra:
            args.extend(extra)
        env = os.environ.copy()
        stage = fault_stage
        if stage is None and maint_faults and not maintain_fault_used[0]:
            item = maint_faults[0]
            if item.get('batch') is None or item.get('batch') == -1:
                stage = item.get('stage') or 'gc'
            elif item.get('batch') is not None and len(batches) <= int(item.get('batch')):
                stage = item.get('stage') or 'gc'
        if stage:
            env['SEGMENTD_FAULT_POINT'] = stage
            maintain_fault_used[0] = True
        cpm = _run(args, env=env)
        if cpm.returncode < 0 or cpm.returncode in (137, 9):
            counters['crashes'] += 1
            do_verify()
            cpm = _run(args)
        return cpm
    for idx, batch in enumerate(batches):
        ops = _make_batch_ops(batch, idx, doc_ids, prefix=sc.get('batch_prefix', 'gen'))
        bpath = os.path.join(batch_dir, 'batch-%03d.json' % idx)
        _write_jsonl(bpath, ops)
        expect_rej = False
        batch_fault = None
        if isinstance(batch, dict):
            expect_rej = bool(batch.get('expect_rejected') or batch.get('expect_pressure'))
            batch_fault = batch.get('fault') or batch.get('fault_point')
        if idx in batch_faults:
            batch_fault = batch_fault or batch_faults[idx]
        env = os.environ.copy()
        if batch_fault:
            env['SEGMENTD_FAULT_POINT'] = str(batch_fault)
        cp = _run(['ingest', '--store', store, '--input', bpath], env=env)
        if cp.returncode < 0 or cp.returncode in (137, 9):
            counters['crashes'] += 1
            do_verify()
            cp = _run(['ingest', '--store', store, '--input', bpath])
            if cp.returncode == 0:
                _update_doc_set(doc_ids, ops)
        elif cp.returncode == 2:
            counters['ingest_rejected'] += 1
            do_maintain([])
            if not expect_rej and not sc.get('keep_pressure'):
                _set_limit(store, _default_release_limit(store))
                do_maintain([])
                cp2 = _run(['ingest', '--store', store, '--input', bpath])
                if cp2.returncode == 0:
                    _update_doc_set(doc_ids, ops)
            elif expect_rej and not sc.get('keep_pressure') and sc.get('release_after_rejection', True):
                _set_limit(store, _default_release_limit(store))
                do_maintain([])
        elif cp.returncode != 0:
            if expect_rej:
                counters['ingest_rejected'] += 1
            else:
                raise SegmentDError('REPLAY_INGEST_FAILED', _run_text(cp.stderr))
        else:
            _update_doc_set(doc_ids, ops)
            if batch_fault in ('gc', 'reclaim', 'old_segment_gc'):
                env2 = os.environ.copy()
                env2['SEGMENTD_FAULT_POINT'] = str(batch_fault)
                cpg = _run(['maintain', '--store', store, '--gc-only'], env=env2)
                if cpg.returncode < 0 or cpg.returncode in (137, 9):
                    counters['crashes'] += 1
                    do_verify()
        for ev in after_events.get(idx, []):
            action = _apply_disk_event(store, ev, release_default=_default_release_limit(store))
            if action == 'release':
                do_maintain([])
            else:
                _run(['maintain', '--store', store, '--gc-only'])
        maint_after = bool(sc.get('maintain_after_each_batch'))
        if sc.get('maintain_after_batch') == idx or sc.get('maintenance_after_batch') == idx:
            maint_after = True
        if isinstance(sc.get('maintain_after_batches'), list) and idx in sc.get('maintain_after_batches'):
            maint_after = True
        if maint_after:
            do_maintain([])
        if isinstance(sc.get('maintenance'), list):
            for ent in sc.get('maintenance'):
                if isinstance(ent, dict) and int(ent.get('after_batch', -1)) == idx:
                    extra = []
                    if ent.get('force'):
                        extra.append('--force')
                    if ent.get('budget') is not None:
                        extra.extend(['--budget', str(int(ent['budget']))])
                    do_maintain(extra)
    rounds = int(sc.get('maintenance_rounds', sc.get('maintain_rounds', 0)))
    if sc.get('maintain') is True and rounds == 0:
        rounds = 1
    if isinstance(sc.get('maintenance'), int):
        rounds = int(sc.get('maintenance'))
    for _ in range(max(0, rounds)):
        extra = []
        if sc.get('force_maintenance'):
            extra.append('--force')
        if sc.get('maintenance_budget_bytes') is not None:
            extra.extend(['--budget', str(int(sc.get('maintenance_budget_bytes')))])
        do_maintain(extra)
    keep_pressure = bool(sc.get('keep_pressure'))
    if not keep_pressure:
        stp = os.path.join(store, 'state', 'pressure.json')
        try:
            with open(stp, 'r', encoding='utf-8') as f:
                ps = json.load(f)
        except Exception:
            ps = {'level': 'normal'}
        if ps.get('level') != 'normal':
            _set_limit(store, _default_release_limit(store))
            do_maintain([])
    for p in procs:
        try:
            p.terminate()
        except Exception:
            pass
    for p in procs:
        try:
            p.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                p.kill()
            except Exception:
                pass
            try:
                p.communicate(timeout=2)
            except Exception:
                pass
    final_ok = do_verify()
    counters['verify_ok'] = bool(counters['verify_ok'] and final_ok)
    mf = load_manifest(store, recover=True)
    if mf is not None:
        segments_after = len(mf.get('segments', []))
        current_gen = mf.get('generation')
    else:
        segments_after = 1 if v1_mode else 0
        current_gen = 0
    qov = query_overview(store)
    mc, mb = merge_summary(store)
    gens = set(qov.get('generations', set()))
    if not gens:
        gens.add(current_gen)
    mig_state = None
    try:
        with open(os.path.join(store, 'state', 'migration.json'), 'r', encoding='utf-8') as f:
            mig_state = json.load(f)
    except Exception:
        mig_state = None
    migration_resume_count = int((mig_state or {}).get('resume_count', 0)) if mig_state else 0
    summary = {
        'segments_before': int(segments_before),
        'segments_after': int(segments_after),
        'merge_events': int(mc),
        'merge_bytes_written': int(mb),
        'disk_mode_transitions': int(disk_transition_count(store)),
        'p99_ms': round(float(qov.get('p99_ms', 0.0)), 3),
        'snapshot_generations': int(len(gens)),
        'search_errors': int(qov.get('errors', 0)),
        'migration_resume_count': int(migration_resume_count),
        'verify_ok': bool(counters['verify_ok']),
        'crash_recoveries': int(counters['crashes']),
        'ingest_rejected': int(counters['ingest_rejected']),
        'final_generation': current_gen,
        'workdir': workdir,
    }
    atomic_write_json(os.path.join(workdir, 'summary.json'), summary)
    if os.path.isdir(store):
        atomic_write_json(os.path.join(store, 'summary.json'), summary)
    return summary
