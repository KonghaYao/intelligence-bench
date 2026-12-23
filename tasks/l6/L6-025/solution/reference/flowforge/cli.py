"""Command line interface for flowforge."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional

from .replay import SimCrash, inspect_state, run_migration, run_replay


def _print_json(obj):
    print(json.dumps(obj, ensure_ascii=False, sort_keys=True))


def _cmd_migrate(args):
    try:
        result = run_migration(args.state, to_version=args.to)
    except Exception as exc:
        print("migrate error: %s" % exc, file=sys.stderr)
        return 1
    _print_json(result)
    return 0


def _cmd_inspect(args):
    try:
        result = inspect_state(args.state)
    except Exception as exc:
        print("inspect error: %s" % exc, file=sys.stderr)
        return 1
    _print_json(result)
    return 0


def _cmd_replay(args):
    try:
        summary = run_replay(args.scenario, args.workdir)
    except SimCrash as exc:
        print("SIGKILL fault injected at %s for %s on worker %s" % (exc.phase, exc.order_id, exc.worker), file=sys.stderr)
        return 137
    except Exception as exc:
        print("replay error: %s" % exc, file=sys.stderr)
        return 1
    _print_json({"ok": True, "workdir": str(args.workdir), "summary": summary})
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="flowforge")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("migrate")
    p.add_argument("--state", required=True)
    p.add_argument("--to", type=int, default=2)
    p.set_defaults(func=_cmd_migrate)

    p = sub.add_parser("inspect")
    p.add_argument("--state", required=True)
    p.set_defaults(func=_cmd_inspect)

    p = sub.add_parser("replay")
    p.add_argument("--scenario", required=True)
    p.add_argument("--workdir", required=True)
    p.set_defaults(func=_cmd_replay)

    return parser


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
