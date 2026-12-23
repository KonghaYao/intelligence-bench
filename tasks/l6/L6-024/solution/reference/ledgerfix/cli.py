import argparse
import json
import sys

from .errors import LedgerfixError
from .service import (
    migrate_command,
    repair_command,
    replay_command,
    run_command,
    status_command,
    verify_command,
)


def _print_json(value):
    print(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2))


def build_parser():
    parser = argparse.ArgumentParser(prog="ledgerfix")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run")
    run.add_argument("--db", required=True)
    run.add_argument("--events", required=True)
    run.add_argument("--outbox", required=True)
    run.add_argument("--now", type=int, default=None)

    status = sub.add_parser("status")
    status.add_argument("--db", required=True)
    status.add_argument("--json", action="store_true", dest="json_output")

    verify = sub.add_parser("verify")
    verify.add_argument("--db", required=True)
    verify.add_argument("--events", required=True)
    verify.add_argument("--outbox", required=True)
    verify.add_argument("--json", action="store_true", dest="json_output")

    repair = sub.add_parser("repair")
    repair.add_argument("--db", required=True)
    repair.add_argument("--events", required=True)
    repair.add_argument("--outbox", required=True)
    repair.add_argument("--now", type=int, default=None)

    replay = sub.add_parser("replay")
    replay.add_argument("--db", required=True)
    replay.add_argument("--events", required=True)
    replay.add_argument("--outbox", required=True)
    replay.add_argument("--now", type=int, default=None)

    migrate = sub.add_parser("migrate")
    migrate.add_argument("--db", required=True)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            return run_command(args.db, args.events, args.outbox, args.now)
        if args.command == "status":
            data = status_command(args.db)
            if args.json_output:
                _print_json(data)
            else:
                for key in (
                    "matched",
                    "underpaid",
                    "overpaid",
                    "orphan",
                    "missing_payment",
                    "quarantine",
                    "conflicts",
                ):
                    print("%s=%s" % (key, data.get(key, 0)))
            return 0
        if args.command == "verify":
            code, report = verify_command(args.db, args.events, args.outbox)
            if args.json_output:
                _print_json(report)
            else:
                print(json.dumps(report, ensure_ascii=False, sort_keys=True))
            return code
        if args.command == "repair":
            return repair_command(args.db, args.events, args.outbox, args.now)
        if args.command == "replay":
            return replay_command(args.db, args.events, args.outbox, args.now)
        if args.command == "migrate":
            return migrate_command(args.db)
        return 2
    except LedgerfixError as exc:
        print("ledgerfix: %s" % exc, file=sys.stderr)
        return 2
