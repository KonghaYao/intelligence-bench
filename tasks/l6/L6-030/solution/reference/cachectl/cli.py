import os
import sys
import json
import argparse
from .util import canonical
from .engine import run_cache, run_v1
from .tools import migrate_cache, verify_cache, gc_cache, route_show, route_rebalance, cache_stats


def _load_spec(path):
    if path == '-':
        return json.load(sys.stdin)
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def main(argv=None):
    ap = argparse.ArgumentParser(prog='cachectl')
    sub = ap.add_subparsers(dest='cmd')
    p_run = sub.add_parser('run')
    p_run.add_argument('--cache', required=True)
    p_run.add_argument('--workspace', required=True)
    p_run.add_argument('--spec', required=True)
    p_run.add_argument('--v1', action='store_true')
    p_mig = sub.add_parser('migrate')
    p_mig.add_argument('--cache', required=True)
    p_mig.add_argument('--to', default='2')
    p_ver = sub.add_parser('verify')
    p_ver.add_argument('--cache', required=True)
    p_ver.add_argument('--json', action='store_true')
    p_gc = sub.add_parser('gc')
    p_gc.add_argument('--cache', required=True)
    p_gc.add_argument('--json', action='store_true')
    p_route = sub.add_parser('route')
    p_route.add_argument('--cache', required=True)
    p_route.add_argument('action', choices=['show', 'rebalance'])
    p_rep = sub.add_parser('replay')
    p_rep.add_argument('--scenario', required=True)
    p_rep.add_argument('--workdir', required=True)
    p_stats = sub.add_parser('stats')
    p_stats.add_argument('--cache', required=True)
    args = ap.parse_args(argv)
    try:
        if args.cmd == 'run':
            spec = _load_spec(args.spec)
            if args.v1:
                result = run_v1(spec, args.workspace, args.cache)
            else:
                result = run_cache(spec, args.workspace, args.cache)
            print(canonical(result))
            return 0
        if args.cmd == 'migrate':
            result = migrate_cache(args.cache, int(args.to))
            print(canonical(result))
            return 0
        if args.cmd == 'verify':
            result = verify_cache(args.cache)
            print(canonical(result))
            return 0 if result.get('ok') else 1
        if args.cmd == 'gc':
            result = gc_cache(args.cache)
            print(canonical(result))
            return 0
        if args.cmd == 'route':
            if args.action == 'show':
                result = route_show(args.cache)
            else:
                result = route_rebalance(args.cache)
            print(canonical(result))
            return 0
        if args.cmd == 'replay':
            from .replay import run_replay
            result = run_replay(args.scenario, args.workdir)
            print(canonical(result))
            return 0 if not result.get('failures') else 1
        if args.cmd == 'stats':
            print(canonical(cache_stats(args.cache)))
            return 0
    except Exception as exc:
        sys.stderr.write(str(exc) + chr(10))
        return 2
    ap.print_help()
    return 2
