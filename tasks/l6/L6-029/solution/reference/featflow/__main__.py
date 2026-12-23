'''Command line entry point for featflow.'''

import argparse
import json
import sys

from .core import Registry
from .replay import ReplayRunner


def _print(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, sort_keys=True) + chr(10))


def cmd_migrate(args):
    if int(args.to) != 2:
        raise SystemExit('only --to 2 is supported')
    data = Registry.migrate_file(args.registry, 2)
    _print({'ok': True, 'registry': args.registry, 'schema_version': data.get('schema_version'), 'features': sorted(data.get('features', {}).keys())})
    return 0


def cmd_switch(args):
    reg = Registry.load(args.registry)
    changed = reg.switch(args.feature, args.to_version)
    _print({'ok': True, 'feature': args.feature, 'active': reg.active_version(args.feature), 'changed': bool(changed)})
    return 0


def cmd_rollback(args):
    reg = Registry.load(args.registry)
    changed = reg.rollback(args.feature)
    _print({'ok': True, 'feature': args.feature, 'active': reg.active_version(args.feature), 'changed': bool(changed)})
    return 0


def cmd_replay(args):
    runner = ReplayRunner(args.scenario, args.workdir)
    summary = runner.run()
    _print(summary)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m featflow')
    sub = parser.add_subparsers(dest='command')
    p = sub.add_parser('migrate')
    p.add_argument('--registry', required=True)
    p.add_argument('--to', required=True, type=int)
    p.set_defaults(func=cmd_migrate)
    p = sub.add_parser('switch')
    p.add_argument('--registry', required=True)
    p.add_argument('--feature', required=True)
    p.add_argument('--to-version', required=True)
    p.set_defaults(func=cmd_switch)
    p = sub.add_parser('rollback')
    p.add_argument('--registry', required=True)
    p.add_argument('--feature', required=True)
    p.set_defaults(func=cmd_rollback)
    p = sub.add_parser('replay')
    p.add_argument('--scenario', required=True)
    p.add_argument('--workdir', required=True)
    p.set_defaults(func=cmd_replay)
    args = parser.parse_args(argv)
    if not hasattr(args, 'func'):
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == '__main__':
    raise SystemExit(main())
