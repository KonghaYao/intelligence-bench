"""Command line interface for syncnote."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional

from .replay import ReplayRunner, migrate_store, verify_store


def _print_json(obj):
    print(json.dumps(obj, ensure_ascii=False, sort_keys=True))


def _cmd_migrate(args):
    try:
        result = migrate_store(args.store, to_version=args.to)
    except Exception as exc:
        print("migrate error: %s" % exc, file=sys.stderr)
        return 1
    _print_json(result)
    return 0


def _cmd_verify(args):
    try:
        result = verify_store(args.store)
    except Exception as exc:
        print("verify error: %s" % exc, file=sys.stderr)
        return 1
    _print_json(result)
    return 0


def _cmd_replay(args):
    try:
        runner = ReplayRunner(args.scenario, args.workdir)
        summary = runner.run()
    except Exception as exc:
        print("replay error: %s" % exc, file=sys.stderr)
        return 1
    _print_json({"ok": True, "summary": summary})
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="syncnote")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("migrate")
    p.add_argument("--store", required=True)
    p.add_argument("--to", type=int, default=2)
    p.set_defaults(func=_cmd_migrate)

    p = sub.add_parser("verify")
    p.add_argument("--store", required=True)
    p.set_defaults(func=_cmd_verify)

    p = sub.add_parser("replay")
    p.add_argument("--scenario", required=True)
    p.add_argument("--workdir", required=True)
    p.set_defaults(func=_cmd_replay)

    return parser


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
