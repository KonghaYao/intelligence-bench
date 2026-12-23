import argparse
import json
import os
import sys

from .errors import GraphSpecError
from .graph import load_graph_file
from .planner import build_plan
from .validator import PlanValidationError, load_plan_file


def _write_plan(path, plan):
    payload = json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)


def _run_plan(args):
    try:
        graph = load_graph_file(args.graph)
        plan = build_plan(graph)
    except GraphSpecError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    try:
        _write_plan(args.out, plan)
    except OSError as exc:
        print("OUTPUT_ERROR: {}".format(exc), file=sys.stderr)
        return 1
    return 0


def _run_validate(args):
    try:
        load_plan_file(args.plan)
    except PlanValidationError as exc:
        print("INVALID_PLAN: {}".format(exc), file=sys.stderr)
        return 1
    print("VALID")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m refactor_planner")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan", help="generate a migration plan")
    plan_parser.add_argument("--graph", required=True, help="input graph JSON")
    plan_parser.add_argument("--out", required=True, help="output plan JSON")
    plan_parser.set_defaults(handler=_run_plan)

    validate_parser = subparsers.add_parser("validate", help="validate a plan JSON")
    validate_parser.add_argument("--plan", required=True, help="plan JSON")
    validate_parser.set_defaults(handler=_run_validate)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.handler(args)
