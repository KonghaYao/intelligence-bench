import argparse
import json
import sys

from .checker import check_plan
from .errors import ConcurrencyError, MigrationError, PlanError
from .inventory import load_inventory, validate_inventory
from .planner import build_plan


def _write_plan(path, plan):
    serialized = (
        json.dumps(plan, ensure_ascii=False, sort_keys=True, indent=2)
        + "\n"
    )
    with open(path, "wb") as handle:
        handle.write(serialized.encode("utf-8"))


def _load_plan(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PlanError(f"cannot load plan: {exc}") from exc


def _build_parser():
    parser = argparse.ArgumentParser(prog="test_migrator")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("--inventory", required=True)
    plan_parser.add_argument("--out", required=True)
    plan_parser.add_argument("--max-parallel", type=int, required=True)

    check_parser = subparsers.add_parser("check")
    check_parser.add_argument("--plan", required=True)

    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "plan":
        try:
            if args.max_parallel < 1:
                raise ConcurrencyError("max-parallel must be at least 1")

            raw_inventory = load_inventory(args.inventory)
            inventory = validate_inventory(raw_inventory)
            plan = build_plan(inventory, args.max_parallel)
            _write_plan(args.out, plan)
        except MigrationError as exc:
            print(f"{exc.prefix} {exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"OUTPUT_ERROR: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.command == "check":
        try:
            plan = _load_plan(args.plan)
            check_plan(plan)
        except PlanError as exc:
            print(f"{exc.prefix} {exc}", file=sys.stderr)
            return 1

        print("VALID")
        return 0

    return 2
