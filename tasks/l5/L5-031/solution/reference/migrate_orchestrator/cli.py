import argparse
import sys

from .engine import (
    InputError,
    execute_plan,
    load_json,
    validate_inputs,
    write_report,
)


def build_parser():
    parser = argparse.ArgumentParser(prog="migrate_orchestrator")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="Execute a migration plan")
    run_parser.add_argument("--plan", required=True, help="Path to plan JSON")
    run_parser.add_argument("--sim", required=True, help="Path to simulation JSON")
    run_parser.add_argument("--out", required=True, help="Path to output report JSON")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        plan = load_json(args.plan)
        simulation = load_json(args.sim)
        validate_inputs(plan, simulation)
    except InputError as exc:
        print(f"input error: {exc}", file=sys.stderr)
        return 2

    try:
        report = execute_plan(plan, simulation)
        write_report(report, args.out)
    except OSError as exc:
        print(f"output error: {exc}", file=sys.stderr)
        return 1

    return 0
