import argparse
import json
import sys
from pathlib import Path

from .core import (
    STEPS,
    VERSION_INDEX,
    VERSIONS,
    LockBusy,
    MigrationError,
    apply_one_step,
    compute_status,
    load_ledger,
    pending_steps,
    read_schema_version,
    read_view,
    recover,
    rollback_one_step,
    root_lock,
    verify_root,
)


def build_parser():
    parser = argparse.ArgumentParser(prog="migrator")
    sub = parser.add_subparsers(dest="command", required=True)

    plan_p = sub.add_parser("plan")
    plan_p.add_argument("--root", required=True)

    status_p = sub.add_parser("status")
    status_p.add_argument("--root", required=True)
    status_p.add_argument("--json", action="store_true", dest="json_flag")

    apply_p = sub.add_parser("apply")
    apply_p.add_argument("--root", required=True)
    apply_p.add_argument("--to", required=True, choices=VERSIONS)

    verify_p = sub.add_parser("verify")
    verify_p.add_argument("--root", required=True)

    rollback_p = sub.add_parser("rollback")
    rollback_p.add_argument("--root", required=True)

    read_p = sub.add_parser("read")
    read_p.add_argument("--root", required=True)
    read_p.add_argument("--version", required=True, choices=VERSIONS)
    read_p.add_argument("--out", required=True)

    return parser


def print_locked():
    print("LOCKED: another migration command is running", file=sys.stderr)


def cmd_plan(args):
    root = Path(args.root)
    try:
        version = read_schema_version(root)
        print(json.dumps(pending_steps(version), ensure_ascii=False))
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def cmd_status(args):
    root = Path(args.root)
    try:
        payload = compute_status(root)
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def cmd_apply(args):
    root = Path(args.root)
    target = args.to
    try:
        with root_lock(root):
            recover(root)
            current = read_schema_version(root)
            if VERSION_INDEX[target] < VERSION_INDEX[current]:
                print("ERROR: target version is lower than current version", file=sys.stderr)
                return 2

            current_index = VERSION_INDEX[current]
            target_index = VERSION_INDEX[target]
            for index in range(current_index, target_index):
                apply_one_step(root, STEPS[index])
        return 0
    except LockBusy:
        print_locked()
        return 3
    except MigrationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def cmd_verify(args):
    root = Path(args.root)
    valid, payload = verify_root(root)
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if valid else 1


def cmd_rollback(args):
    root = Path(args.root)
    try:
        with root_lock(root):
            recover(root)
            did_rollback = rollback_one_step(root)
            if not did_rollback:
                print("ERROR: no applied step to rollback", file=sys.stderr)
                return 2
        return 0
    except LockBusy:
        print_locked()
        return 3
    except MigrationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def cmd_read(args):
    root = Path(args.root)
    try:
        read_view(root, args.version, args.out)
        return 0
    except MigrationError as exc:
        message = str(exc)
        print(f"ERROR: {message}", file=sys.stderr)
        if "newer than current" in message:
            return 2
        return 1
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "plan":
        return cmd_plan(args)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "apply":
        return cmd_apply(args)
    if args.command == "verify":
        return cmd_verify(args)
    if args.command == "rollback":
        return cmd_rollback(args)
    if args.command == "read":
        return cmd_read(args)
    return 1
