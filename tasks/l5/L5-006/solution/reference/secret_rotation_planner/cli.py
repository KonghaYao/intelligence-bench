import argparse
import json
import sys
from pathlib import Path

from .checker import validate_plan
from .errors import SpecValidationError
from .planner import build_plan, serialize_plan
from .spec import load_spec


def _run_plan(args):
    try:
        spec = load_spec(args.spec)
        plan = build_plan(spec)
        serialized = serialize_plan(plan)
    except SpecValidationError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    try:
        Path(args.out).write_text(serialized, encoding="utf-8")
    except OSError as exc:
        print(f"OUTPUT_ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


def _run_check(args):
    try:
        text = Path(args.plan).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        print(f"INVALID_PLAN: cannot read plan: {exc}", file=sys.stderr)
        return 1
    try:
        plan = json.loads(text)
    except (json.JSONDecodeError, TypeError) as exc:
        print(f"INVALID_PLAN: invalid JSON: {exc}", file=sys.stderr)
        return 1

    valid, reason = validate_plan(plan)
    if valid:
        print("VALID")
        return 0

    print(f"INVALID_PLAN: {reason}", file=sys.stderr)
    return 1


def _build_parser():
    parser = argparse.ArgumentParser(prog="secret_rotation_planner")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("--spec", required=True)
    plan_parser.add_argument("--out", required=True)
    plan_parser.set_defaults(handler=_run_plan)

    check_parser = subparsers.add_parser("check")
    check_parser.add_argument("--plan", required=True)
    check_parser.set_defaults(handler=_run_check)

    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    return args.handler(args)
