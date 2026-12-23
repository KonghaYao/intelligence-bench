import argparse
import json
import sys

from .core import AlreadyLocked, get_status, run_command, verify_command


def build_parser():
    parser = argparse.ArgumentParser(prog="spooler")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run")
    p_run.add_argument("--config", required=True)
    p_run.add_argument("--once", action="store_true")

    p_status = sub.add_parser("status")
    p_status.add_argument("--state", required=True)
    p_status.add_argument("--json", action="store_true")

    p_verify = sub.add_parser("verify")
    p_verify.add_argument("--state", required=True)
    p_verify.add_argument("--out", required=True)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "run":
        try:
            return run_command(args.config, once=args.once)
        except AlreadyLocked as exc:
            sys.stderr.write("LOCKED: " + str(exc) + "\n")
            sys.stderr.flush()
            return 3
        except Exception as exc:
            sys.stderr.write("ERROR: " + str(exc) + "\n")
            sys.stderr.flush()
            return 2

    if args.command == "status":
        try:
            data = get_status(args.state)
            sys.stdout.write(
                json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
            sys.stdout.flush()
            return 0
        except Exception as exc:
            sys.stderr.write("ERROR: " + str(exc) + "\n")
            sys.stderr.flush()
            return 2

    if args.command == "verify":
        try:
            report = verify_command(args.state, args.out)
            return 0 if report.get("valid") else 1
        except Exception as exc:
            sys.stderr.write("ERROR: " + str(exc) + "\n")
            sys.stderr.flush()
            return 2

    return 2
