import argparse
import sys

from .common import (
    LakePlanError,
    atomic_write_json,
    load_json,
    validate_catalog,
    validate_policy,
)
from .core import build_evolution, validate_evolution
from .runner import run_next


def _emit_error(message):
    sys.stdout.write(message + "\n")
    sys.stderr.write(message + "\n")


def _cmd_plan(args):
    catalog = load_json(args.catalog)
    validate_catalog(catalog)
    policy = load_json(args.policy)
    validate_policy(policy)
    evolution = build_evolution(catalog, policy)
    atomic_write_json(args.out, evolution)
    return 0


def _cmd_validate(args):
    try:
        catalog = load_json(args.catalog)
        validate_catalog(catalog)
        policy = load_json(args.policy)
        validate_policy(policy)
        evolution = load_json(args.evolution)
        validate_evolution(evolution, catalog, policy)
    except Exception as exc:
        _emit_error(f"INVALID_PLAN: {exc}")
        return 1

    sys.stdout.write("VALID\n")
    return 0


def _cmd_run(args):
    catalog = load_json(args.catalog)
    validate_catalog(catalog)
    evolution = load_json(args.evolution)
    run_next(evolution, catalog, args.state, args.out)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="lakeplan")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("--catalog", required=True)
    plan_parser.add_argument("--policy", required=True)
    plan_parser.add_argument("--out", required=True)

    validate_parser = subparsers.add_parser("validate")
    validate_parser.add_argument("--evolution", required=True)
    validate_parser.add_argument("--catalog", required=True)
    validate_parser.add_argument("--policy", required=True)

    run_parser = subparsers.add_parser("run")
    run_parser.add_argument("--evolution", required=True)
    run_parser.add_argument("--catalog", required=True)
    run_parser.add_argument("--state", required=True)
    run_parser.add_argument("--out", required=True)

    args = parser.parse_args(argv)

    try:
        if args.command == "plan":
            return _cmd_plan(args)
        if args.command == "validate":
            return _cmd_validate(args)
        if args.command == "run":
            return _cmd_run(args)
    except LakePlanError as exc:
        _emit_error(str(exc))
        return 2
    except Exception as exc:
        _emit_error(f"INVALID_INPUT: {exc}")
        return 2

    return 2
