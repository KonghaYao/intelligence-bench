import argparse
import json
import sys

from .common import (
    DependencyCycleError,
    InfeasibleError,
    PlanValidationError,
    RequestError,
    SimulationError,
    atomic_write_json,
    read_json,
)
from .planner import build_plan
from .request import parse_request
from .simulator import simulate as run_simulate
from .validator import validate_plan_obj


def _build_parser():
    parser = argparse.ArgumentParser(prog="python -m evolve_planner")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("--request", required=True)
    plan_parser.add_argument("--out", required=True)

    validate_parser = subparsers.add_parser("validate")
    validate_parser.add_argument("--plan", required=True)

    simulate_parser = subparsers.add_parser("simulate")
    simulate_parser.add_argument("--plan", required=True)
    simulate_parser.add_argument("--state", required=True)
    simulate_parser.add_argument("--out", required=True)

    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "plan":
            try:
                raw_request = read_json(args.request)
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise RequestError(f"cannot read request JSON: {exc}")
            request = parse_request(raw_request)
            plan = build_plan(request)
            atomic_write_json(args.out, plan)
            return 0

        if args.command == "validate":
            try:
                plan = read_json(args.plan)
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise PlanValidationError(f"cannot read plan JSON: {exc}")
            validate_plan_obj(plan)
            print("VALID")
            return 0

        if args.command == "simulate":
            run_simulate(args.plan, args.state, args.out)
            return 0

    except RequestError as exc:
        print(f"INVALID_REQUEST: {exc}", file=sys.stderr)
        return 2
    except DependencyCycleError as exc:
        print(f"DEPENDENCY_CYCLE: {exc}", file=sys.stderr)
        return 2
    except InfeasibleError as exc:
        print(f"INFEASIBLE_PLAN: {exc}", file=sys.stderr)
        return 2
    except PlanValidationError as exc:
        print(f"INVALID_PLAN: {exc}", file=sys.stderr)
        return 1
    except SimulationError as exc:
        print(f"SIMULATION_ERROR: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    parser.print_help(sys.stderr)
    return 2
