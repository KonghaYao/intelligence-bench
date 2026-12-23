import argparse
import json
import sys

from .errors import PlanValidationError, ProtoEvolveError, RolloutError
from .io_utils import atomic_write_json
from .planner import build_plan
from .rollout import execute_rollout
from .validator import validate_plan_data


def _read_json_for_plan(path, label):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as error:
        raise ProtoEvolveError("INVALID_INPUT", "cannot read " + label + ": " + str(error))


def _command_plan(args):
    try:
        protocols_raw = _read_json_for_plan(args.protocols, "protocols.json")
        fleet_raw = _read_json_for_plan(args.fleet, "fleet.json")
        policy_raw = _read_json_for_plan(args.policy, "policy.json")
        plan = build_plan(protocols_raw, fleet_raw, policy_raw)
        atomic_write_json(args.out, plan)
        return 0
    except ProtoEvolveError as error:
        sys.stdout.write(error.code + ": " + error.message + "\n")
        return 2


def _command_validate(args):
    try:
        try:
            with open(args.plan, "r", encoding="utf-8") as handle:
                plan = json.load(handle)
        except (OSError, ValueError) as error:
            raise PlanValidationError("cannot read plan: " + str(error))
        validate_plan_data(plan)
        sys.stdout.write("VALID\n")
        return 0
    except PlanValidationError as error:
        sys.stdout.write("INVALID_PLAN: " + str(error) + "\n")
        return 1


def _command_rollout(args):
    try:
        try:
            with open(args.plan, "r", encoding="utf-8") as handle:
                plan = json.load(handle)
        except (OSError, ValueError) as error:
            raise RolloutError("cannot read plan: " + str(error))
        execute_rollout(plan, args.state, args.window, args.out)
        return 0
    except RolloutError as error:
        sys.stdout.write("ROLLOUT_ERROR: " + str(error) + "\n")
        return 2


def build_parser():
    parser = argparse.ArgumentParser(prog="protoevolve")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("--fleet", required=True)
    plan_parser.add_argument("--protocols", required=True)
    plan_parser.add_argument("--policy", required=True)
    plan_parser.add_argument("--out", required=True)
    plan_parser.set_defaults(handler=_command_plan)

    validate_parser = subparsers.add_parser("validate")
    validate_parser.add_argument("--plan", required=True)
    validate_parser.set_defaults(handler=_command_validate)

    rollout_parser = subparsers.add_parser("rollout")
    rollout_parser.add_argument("--plan", required=True)
    rollout_parser.add_argument("--state", required=True)
    rollout_parser.add_argument("--window", required=True, type=int)
    rollout_parser.add_argument("--out", required=True)
    rollout_parser.set_defaults(handler=_command_rollout)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.handler(args)
