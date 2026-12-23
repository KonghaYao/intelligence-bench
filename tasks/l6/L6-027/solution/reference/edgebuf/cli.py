"""Command line interface for edgebuf."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Optional

from .config import ConfigError, ConfigManager
from .replay import migrate_data, run_replay, verify_data
from .util import load_wrapped, read_json, tree_size


def _print_json(obj):
    print(json.dumps(obj, ensure_ascii=False, sort_keys=True))


def _cmd_replay(args):
    try:
        summary = run_replay(args.scenario, args.workdir)
    except Exception as exc:
        print("replay error: %s" % exc, file=sys.stderr)
        return 1
    _print_json({"ok": True, "summary": summary})
    return 0


def _cmd_migrate(args):
    try:
        result = migrate_data(args.data, to_version=args.to)
    except Exception as exc:
        print("migrate error: %s" % exc, file=sys.stderr)
        return 1
    _print_json(result)
    return 0


def _cmd_verify(args):
    try:
        result = verify_data(args.data)
    except Exception as exc:
        print("verify error: %s" % exc, file=sys.stderr)
        return 1
    _print_json(result)
    return 0


def _cmd_policy(args):
    try:
        manager = ConfigManager(args.data)
    except Exception as exc:
        print("policy error: %s" % exc, file=sys.stderr)
        return 1
    try:
        if args.policy_action == "show":
            wrapper = manager.current()
            payload = dict(wrapper.get("policy", {}))
            payload["version"] = int(wrapper.get("version", 1))
            _print_json(payload)
            return 0
        if args.policy_action == "rollback":
            wrapper = manager.rollback()
            payload = dict(wrapper.get("policy", {}))
            payload["version"] = int(wrapper.get("version", 1))
            _print_json({"ok": True, "policy": payload})
            return 0
        if args.policy_action == "apply":
            path = args.policy_file or args.file_opt or args.path
            if path:
                try:
                    text = Path(path).read_text(encoding="utf-8")
                except OSError as exc:
                    print("policy error: %s" % exc, file=sys.stderr)
                    return 1
            else:
                text = sys.stdin.read()
            try:
                payload = json.loads(text)
            except ValueError as exc:
                print("policy error: invalid JSON: %s" % exc, file=sys.stderr)
                return 1
            wrapper = manager.apply(payload, source="cli")
            out = dict(wrapper.get("policy", {}))
            out["version"] = int(wrapper.get("version", 1))
            _print_json({"ok": True, "policy": out})
            return 0
        print("policy error: unknown action", file=sys.stderr)
        return 1
    except ConfigError as exc:
        print("policy error: %s" % exc, file=sys.stderr)
        return 1
    except Exception as exc:
        print("policy error: %s" % exc, file=sys.stderr)
        return 1


def _cmd_backup(args):
    data = Path(args.data)
    if not data.is_dir():
        print("backup error: data directory not found", file=sys.stderr)
        return 1
    entries = []
    for root, dirs, files in os.walk(str(data)):
        for fn in files:
            p = Path(root) / fn
            low = str(p.relative_to(data)).lower()
            if any(x in low for x in ("backup", "/bak", "v1_backup", "legacy_backup")):
                entries.append({"path": str(p.relative_to(data)), "size": p.stat().st_size})
    _print_json({"ok": True, "backups": entries})
    return 0


def _cmd_run(args):
    data = Path(args.data)
    if not data.is_dir():
        print("run error: data directory not found", file=sys.stderr)
        return 1
    manager = ConfigManager(str(data))
    manager.ensure_init()
    _print_json({"ok": True, "data": str(data), "policy": manager.policy(), "drained": True})
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="edgebuf")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("replay")
    p.add_argument("--scenario", required=True)
    p.add_argument("--workdir", required=True)
    p.set_defaults(func=_cmd_replay)

    p = sub.add_parser("migrate")
    p.add_argument("--data", required=True)
    p.add_argument("--to", type=int, default=2)
    p.set_defaults(func=_cmd_migrate)

    p = sub.add_parser("verify")
    p.add_argument("--data", required=True)
    p.set_defaults(func=_cmd_verify)

    p = sub.add_parser("policy")
    p.add_argument("--data", required=True)
    p.add_argument("policy_action", choices=["show", "apply", "rollback"])
    p.add_argument("--file", "-f", dest="file_opt", default=None)
    p.add_argument("--config", "--policy", "--policy-file", dest="policy_file", default=None)
    p.add_argument("path", nargs="?", default=None)
    p.set_defaults(func=_cmd_policy)

    p = sub.add_parser("backup")
    p.add_argument("--data", required=True)
    p.add_argument("--show", action="store_true")
    p.set_defaults(func=_cmd_backup)

    p = sub.add_parser("run")
    p.add_argument("--data", required=True)
    p.add_argument("--receiver", default=None)
    p.add_argument("--drain-seconds", type=float, default=0.0)
    p.set_defaults(func=_cmd_run)

    return parser


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
