import argparse
import json
import sys

from .daemon import run_daemon
from .reconciler import (
    apply_package,
    inspect_active,
    migrate_state,
    repair_active,
)


def _parser():
    parser = argparse.ArgumentParser(prog="cfgagent")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("migrate-state")
    p.add_argument("--state", required=True)

    p = sub.add_parser("inspect")
    p.add_argument("--state", required=True)
    p.add_argument("--active", required=True)

    p = sub.add_parser("apply")
    p.add_argument("--state", required=True)
    p.add_argument("--active", required=True)
    p.add_argument("--package", required=True)
    p.add_argument("--healthcheck", required=True)

    p = sub.add_parser("repair")
    p.add_argument("--state", required=True)
    p.add_argument("--active", required=True)

    p = sub.add_parser("daemon")
    p.add_argument("--state", required=True)
    p.add_argument("--active", required=True)
    p.add_argument("--incoming", required=True)
    p.add_argument("--healthcheck", required=True)
    return parser


def _print(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n")
    sys.stdout.flush()


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        if args.command == "migrate-state":
            result = migrate_state(args.state)
            _print(result)
            return 0
        if args.command == "inspect":
            result = inspect_active(args.state, args.active)
            _print(result)
            return 0
        if args.command == "apply":
            rc, result = apply_package(args.state, args.active, args.package, args.healthcheck)
            _print(result)
            return rc
        if args.command == "repair":
            rc, result = repair_active(args.state, args.active)
            _print(result)
            return rc
        if args.command == "daemon":
            return run_daemon(args.state, args.active, args.incoming, args.healthcheck)
    except Exception as exc:
        _print({"ok": False, "error": str(exc)})
        return 1
    return 1
