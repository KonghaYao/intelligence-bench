import argparse
import json
import sys

from .errors import BackfillError, InvalidPlanError, InvalidSpecError
from .executor import run_plan
from .io_utils import atomic_write_json, read_json
from .planner import build_plan


def _build_parser():
    parser = argparse.ArgumentParser(prog="python -m backfill_planner")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("--spec", required=True)
    plan_parser.add_argument("--out", required=True)

    run_parser = subparsers.add_parser("run")
    run_parser.add_argument("--plan", required=True)
    run_parser.add_argument("--state", required=True)
    run_parser.add_argument("--log", required=True)
    run_parser.add_argument("--fail", dest="fail_task", default=None)

    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "plan":
            try:
                spec = read_json(args.spec)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise InvalidSpecError("cannot read spec: %s" % exc)

            plan = build_plan(spec)
            atomic_write_json(args.out, plan)
            return 0

        if args.command == "run":
            try:
                plan = read_json(args.plan)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise InvalidPlanError("cannot read plan: %s" % exc)

            result = run_plan(
                plan,
                state_path=args.state,
                log_path=args.log,
                fail_task=args.fail_task,
            )
            if result == 0:
                print("DONE")
            else:
                print("BLOCKED")
            return result

        parser.error("unknown command")
        return 2
    except BackfillError as exc:
        print("%s: %s" % (exc.prefix, exc), file=sys.stderr)
        return 2
    except OSError as exc:
        print("IO_ERROR: %s" % exc, file=sys.stderr)
        return 2
