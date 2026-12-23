import os
import sys
import json
import time
import signal
import argparse
from .errors import SegmentDError
from .config import ensure_config, load_config
from .writer import read_ops_file, build_store, ingest_store
from .query import acquire_snapshot, query_snapshot
from .metrics import record_event, query_overview, merge_summary, disk_transition_count
from .maintenance import run_maintain
from .migration import migrate_store, rollback_store, schema_add_field, backfill_field, verify_store
from .gc import gc_store

def print_json(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, sort_keys=True) + '\n')
    sys.stdout.flush()

def _parse_format(value, v1_flag=False):
    if v1_flag:
        return 1
    s = str(value).lower()
    if s in ('1', 'v1'):
        return 1
    return 2

def _sleep_interruptible(seconds, stop):
    end = time.time() + max(0.0, float(seconds))
    while time.time() < end and not stop[0]:
        time.sleep(min(0.05, max(0.0, end - time.time())))

def _parse_filter_string(s):
    if '=' in s:
        k, v = s.split('=', 1)
        return (k.strip(), v)
    if ':' in s:
        k, v = s.split(':', 1)
        return (k.strip(), v)
    raise SegmentDError('INVALID_FILTER', 'filter must be key=value')

def _emit_search(mode, snap, result, args):
    if args.ids_only:
        for doc_id in result.get('doc_ids', []):
            sys.stdout.write(str(doc_id) + '\n')
        sys.stdout.flush()
        return
    generation = int(snap.get('generation', 0)) if mode == 'v2' else 0
    obj = {
        'mode': mode,
        'generation': generation,
        'snapshot': snap.get('checksum'),
        'query_tokens': result.get('query_tokens', []),
        'filters': [{'field': k, 'value': v} for k, v in (args._parsed_filters or [])],
        'results': result.get('doc_ids', []),
        'doc_ids': result.get('doc_ids', []),
        'documents': result.get('documents', []),
        'count': len(result.get('doc_ids', [])),
        'matched_count': result.get('matched_count', len(result.get('doc_ids', []))),
    }
    print_json(obj)

def cmd_build(args):
    fmt = _parse_format(args.format, args.v1)
    ops = read_ops_file(args.input_path or args.input_opt)
    res = build_store(args.store, ops, fmt=fmt, reset=not args.no_reset)
    print_json(res)
    return 0

def cmd_ingest(args):
    ops = read_ops_file(args.input_path or args.input_opt)
    res = ingest_store(args.store, ops)
    print_json(res)
    return 0

def cmd_search(args):
    store = args.store
    query = args.query_opt if args.query_opt is not None else (args.query_pos if args.query_pos is not None else '')
    filters = []
    for s in (args.filter or []):
        filters.append(_parse_filter_string(s))
    for s in (args.where or []):
        filters.append(_parse_filter_string(s))
    for s in (args.field or []):
        filters.append(_parse_filter_string(s))
    for c in (args.category or []):
        filters.append(('category', c))
    args._parsed_filters = filters
    stop = [False]
    def handler(signum, frame):
        stop[0] = True
    try:
        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)
    except Exception:
        pass
    if args.watch:
        start = time.time()
        iterations = 0
        duration = float(args.duration or 0.0)
        max_iter = args.repeat
        interval = float(args.interval or 0.0)
        while not stop[0]:
            if duration > 0 and (time.time() - start) >= duration:
                break
            if max_iter is not None and iterations >= int(max_iter):
                break
            lease = None
            t0 = time.perf_counter()
            mode = 'v2'
            snap = {}
            try:
                mode, snap, lease = acquire_snapshot(store, generation=args.generation, ttl=args.lease_ttl)
                res = query_snapshot(store, mode, snap, query, filters=filters, limit=args.limit)
                lat = (time.perf_counter() - t0) * 1000.0
                gen = int(snap.get('generation', 0)) if mode == 'v2' else 0
                record_event(store, 'query', latency_ms=round(lat, 3), generation=gen, result_count=len(res.get('doc_ids', [])), error=None, pid=os.getpid())
                if args.stream:
                    _emit_search(mode, snap, res, args)
            except Exception as exc:
                lat = (time.perf_counter() - t0) * 1000.0
                code = getattr(exc, 'code', exc.__class__.__name__)
                gen = int(snap.get('generation', 0)) if mode == 'v2' and isinstance(snap, dict) else 0
                try:
                    record_event(store, 'query', latency_ms=round(lat, 3), generation=gen, result_count=0, error=str(code), pid=os.getpid())
                except Exception:
                    pass
                if args.stream:
                    print_json({'error': str(code), 'message': str(exc)})
            finally:
                if lease is not None:
                    lease.release()
            iterations += 1
            if interval > 0:
                _sleep_interruptible(interval, stop)
            elif not args.stream:
                time.sleep(0.01)
        return 0
    n = int(args.repeat) if args.repeat is not None else 1
    lease = None
    mode = 'v2'
    snap = {}
    last = None
    t0_total = time.perf_counter()
    try:
        mode, snap, lease = acquire_snapshot(store, generation=args.generation, ttl=args.lease_ttl)
        for i in range(max(1, n)):
            t0 = time.perf_counter()
            try:
                res = query_snapshot(store, mode, snap, query, filters=filters, limit=args.limit)
                lat = (time.perf_counter() - t0) * 1000.0
                gen = int(snap.get('generation', 0)) if mode == 'v2' else 0
                record_event(store, 'query', latency_ms=round(lat, 3), generation=gen, result_count=len(res.get('doc_ids', [])), error=None, pid=os.getpid())
                last = res
                if args.stream and n > 1:
                    _emit_search(mode, snap, res, args)
            except Exception as exc:
                lat = (time.perf_counter() - t0) * 1000.0
                code = getattr(exc, 'code', exc.__class__.__name__)
                gen = int(snap.get('generation', 0)) if mode == 'v2' else 0
                try:
                    record_event(store, 'query', latency_ms=round(lat, 3), generation=gen, result_count=0, error=str(code), pid=os.getpid())
                except Exception:
                    pass
                raise
            if i < n - 1 and args.interval and args.interval > 0:
                _sleep_interruptible(args.interval, stop)
        hold = float(args.hold_after_read or 0.0)
        if hold > 0:
            _sleep_interruptible(hold, stop)
    finally:
        if lease is not None:
            lease.release()
    if last is None:
        return 1
    if not (args.stream and n > 1):
        _emit_search(mode, snap, last, args)
    return 0

def cmd_maintain(args):
    from .maintenance import write_runtime_stats
    res = run_maintain(args.store, force=args.force, budget_override=args.budget, cooldown_override=args.cooldown, gc_only=args.gc_only)
    write_runtime_stats(args.store)
    print_json(res)
    return 0

def cmd_migrate(args):
    res = migrate_store(args.store, to_version=args.to, batch_size=args.batch_size)
    try:
        from .maintenance import write_runtime_stats
        write_runtime_stats(args.store)
    except Exception:
        pass
    print_json(res)
    return 0

def cmd_rollback(args):
    res = rollback_store(args.store)
    print_json(res)
    return 0

def cmd_verify(args):
    res = verify_store(args.store, v1_only=args.v1)
    print_json(res)
    return 0 if res.get('ok') else 1

def cmd_gc(args):
    res = gc_store(args.store, take_write_lock=True, clean_expired=True)
    print_json({'ok': True, 'gc': res})
    return 0

def cmd_schema(args):
    res = schema_add_field(args.store, args.add_field, typ=args.type, default=args.default, max_length=args.max_length)
    print_json(res)
    return 0

def cmd_backfill(args):
    res = backfill_field(args.store, args.field, batch_size=args.batch_size)
    try:
        from .maintenance import write_runtime_stats
        write_runtime_stats(args.store)
    except Exception:
        pass
    print_json(res)
    return 0

def cmd_metrics(args):
    q = query_overview(args.store)
    mc, mb = merge_summary(args.store)
    print_json({
        'query': {'queries': q['queries'], 'errors': q['errors'], 'p99_ms': round(q['p99_ms'], 3), 'generations': sorted(list(q['generations']))},
        'merge_events': mc,
        'merge_bytes_written': mb,
        'disk_mode_transitions': disk_transition_count(args.store),
    })
    return 0

def cmd_replay(args):
    from .replay import run_replay
    res = run_replay(args.scenario, args.workdir)
    print_json(res)
    return 0

def build_parser():
    p = argparse.ArgumentParser(prog='segmentd')
    sub = p.add_subparsers(dest='command')

    b = sub.add_parser('build')
    b.add_argument('--store', required=True)
    b.add_argument('--input', '--file', '--corpus', '-i', dest='input_opt', default=None)
    b.add_argument('input_path', nargs='?', default=None)
    b.add_argument('--format', default='2')
    b.add_argument('--v1', action='store_true')
    b.add_argument('--no-reset', action='store_true')
    b.set_defaults(func=cmd_build)

    ing = sub.add_parser('ingest')
    ing.add_argument('--store', required=True)
    ing.add_argument('--input', '--file', '--batch', '-i', dest='input_opt', default=None)
    ing.add_argument('input_path', nargs='?', default=None)
    ing.set_defaults(func=cmd_ingest)

    s = sub.add_parser('search')
    s.add_argument('--store', required=True)
    s.add_argument('--query', '--q', dest='query_opt', default=None)
    s.add_argument('query_pos', nargs='?', default=None)
    s.add_argument('--filter', action='append', default=[])
    s.add_argument('--where', action='append', default=[])
    s.add_argument('--field', action='append', default=[])
    s.add_argument('--category', action='append', default=[])
    s.add_argument('--limit', type=int, default=None)
    s.add_argument('--generation', type=int, default=None)
    s.add_argument('--lease-ttl', type=float, default=None)
    s.add_argument('--repeat', type=int, default=None)
    s.add_argument('--interval', type=float, default=0.0)
    s.add_argument('--watch', action='store_true')
    s.add_argument('--duration', type=float, default=0.0)
    s.add_argument('--hold-after-read', '--hold', dest='hold_after_read', type=float, default=0.0)
    s.add_argument('--fixed', action='store_true')
    s.add_argument('--ids-only', action='store_true')
    s.add_argument('--stream', action='store_true')
    s.add_argument('--json', action='store_true')
    s.add_argument('--quiet', action='store_true')
    s.set_defaults(func=cmd_search)

    m = sub.add_parser('maintain')
    m.add_argument('--store', required=True)
    m.add_argument('--force', action='store_true')
    m.add_argument('--budget', type=int, default=None)
    m.add_argument('--cooldown', type=float, default=None)
    m.add_argument('--gc-only', action='store_true')
    m.set_defaults(func=cmd_maintain)

    mg = sub.add_parser('migrate')
    mg.add_argument('--store', required=True)
    mg.add_argument('--to', type=int, default=2)
    mg.add_argument('--batch-size', type=int, default=500)
    mg.set_defaults(func=cmd_migrate)

    rb = sub.add_parser('rollback')
    rb.add_argument('--store', required=True)
    rb.set_defaults(func=cmd_rollback)

    v = sub.add_parser('verify')
    v.add_argument('--store', required=True)
    v.add_argument('--v1', action='store_true')
    v.set_defaults(func=cmd_verify)

    g = sub.add_parser('gc')
    g.add_argument('--store', required=True)
    g.set_defaults(func=cmd_gc)

    sch = sub.add_parser('schema')
    sch.add_argument('--store', required=True)
    sch.add_argument('--add-field', dest='add_field', required=True)
    sch.add_argument('--type', default='string')
    sch.add_argument('--default', default=None)
    sch.add_argument('--max-length', type=int, default=None)
    sch.set_defaults(func=cmd_schema)

    bf = sub.add_parser('backfill')
    bf.add_argument('--store', required=True)
    bf.add_argument('--field', required=True)
    bf.add_argument('--batch-size', type=int, default=500)
    bf.set_defaults(func=cmd_backfill)

    mt = sub.add_parser('metrics')
    mt.add_argument('--store', required=True)
    mt.set_defaults(func=cmd_metrics)

    rp = sub.add_parser('replay')
    rp.add_argument('--scenario', required=True)
    rp.add_argument('--workdir', required=True)
    rp.set_defaults(func=cmd_replay)

    ins = sub.add_parser('inspect-v1')
    ins.add_argument('--store', required=True)
    ins.set_defaults(func=lambda a: cmd_verify(argparse.Namespace(store=a.store, v1=True)))
    return p

def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, 'func'):
        parser.print_help()
        return 1
    try:
        return int(args.func(args) or 0)
    except SegmentDError as exc:
        sys.stderr.write(json.dumps({'error': exc.to_dict()}, ensure_ascii=False, sort_keys=True) + '\n')
        sys.stderr.flush()
        return int(exc.exit_code)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0
