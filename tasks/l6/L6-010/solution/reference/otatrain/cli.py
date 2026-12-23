import argparse
import sys

from .engine import (
    CommandError,
    PlanError,
    ScheduleError,
    run_apply,
    run_plan,
    run_rollback,
    run_validate,
)


def build_parser():
    parser = argparse.ArgumentParser(prog="otatrain")
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan")
    p_plan.add_argument("--fleet", required=True)
    p_plan.add_argument("--firmware", required=True)
    p_plan.add_argument("--policy", required=True)
    p_plan.add_argument("--out", required=True)

    p_validate = sub.add_parser("validate")
    p_validate.add_argument("--schedule", required=True)
    p_validate.add_argument("--fleet", required=True)
    p_validate.add_argument("--firmware", required=True)
    p_validate.add_argument("--policy", required=True)

    p_apply = sub.add_parser("apply")
    p_apply.add_argument("--schedule", required=True)
    p_apply.add_argument("--journal", required=True)
    p_apply.add_argument("--window", required=True)
    p_apply.add_argument("--out", required=True)

    p_rollback = sub.add_parser("rollback")
    p_rollback.add_argument("--schedule", required=True)
    p_rollback.add_argument("--journal", required=True)
    p_rollback.add_argument("--batch", required=True)
    p_rollback.add_argument("--current-window", required=True)
    p_rollback.add_argument("--out", required=True)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "plan":
            return run_plan(args)
        if args.command == "validate":
            return run_validate(args)
        if args.command == "apply":
            return run_apply(args)
        if args.command == "rollback":
            return run_rollback(args)
    except PlanError as exc:
        print(f"{exc.code}: {exc.message}", file=sys.stderr)
        return 2
    except ScheduleError as exc:
        print(f"INVALID_SCHEDULE: {exc}", file=sys.stderr)
        return 1
    except CommandError as exc:
        print(f"{exc.code}: {exc.message}", file=sys.stderr)
        return 1

    return 2
