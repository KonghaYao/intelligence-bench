import argparse
import json
import sys

from .planner import PlannerError, build_plan, validate_spec


def _read_spec(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PlannerError("INVALID_INPUT", "cannot read valid JSON spec: " + str(exc))


def _write_plan(path, plan):
    text = json.dumps(plan, ensure_ascii=False, indent=2) + "\n"
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _build_parser():
    parser = argparse.ArgumentParser(prog="delivery_planner")
    subparsers = parser.add_subparsers(dest="command")

    plan_parser = subparsers.add_parser("plan", help="create a delivery plan")
    plan_parser.add_argument("--spec", required=True, help="input specification JSON")
    plan_parser.add_argument("--out", required=True, help="output plan JSON")
    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command != "plan":
        parser.print_help(sys.stderr)
        return 2

    try:
        raw_spec = _read_spec(args.spec)
        spec = validate_spec(raw_spec)
        plan = build_plan(spec)
    except PlannerError as exc:
        print(f"{exc.code}: {exc.message}", file=sys.stderr)
        return 2

    try:
        _write_plan(args.out, plan)
    except OSError as exc:
        print(f"IO_ERROR: cannot write plan: {exc}", file=sys.stderr)
        return 1

    return 0 if plan["feasible"] else 3
