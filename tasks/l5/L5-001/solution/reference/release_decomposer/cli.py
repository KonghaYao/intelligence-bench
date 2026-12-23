import argparse
import sys

from .brief import (
    ensure_component_acyclic,
    ensure_known_dependencies,
    validate_brief,
)
from .errors import DecomposerError
from .io_utils import load_json, write_json_atomic
from .planner import build_plan
from .validator import validate_plan_data


def _build_parser():
    parser = argparse.ArgumentParser(prog='release_decomposer')
    subparsers = parser.add_subparsers(dest='command', required=True)

    plan_parser = subparsers.add_parser('plan')
    plan_parser.add_argument('--brief', required=True)
    plan_parser.add_argument('--out', required=True)

    validate_parser = subparsers.add_parser('validate')
    validate_parser.add_argument('--plan', required=True)

    return parser


def _run_plan(args):
    try:
        raw = load_json(args.brief)
    except (OSError, ValueError) as exc:
        print(
            'INVALID_BRIEF: cannot read brief: %s' % exc,
            file=sys.stderr,
        )
        return 2

    try:
        brief = validate_brief(raw)
        ensure_known_dependencies(brief)
        ensure_component_acyclic(brief)
        plan = build_plan(brief)
    except DecomposerError as exc:
        print('%s: %s' % (exc.code, exc.message), file=sys.stderr)
        return exc.exit_code

    try:
        write_json_atomic(args.out, plan)
    except OSError as exc:
        print('OUTPUT_ERROR: %s' % exc, file=sys.stderr)
        return 1

    return 0


def _run_validate(args):
    try:
        raw = load_json(args.plan)
    except (OSError, ValueError) as exc:
        print(
            'INVALID_PLAN: cannot read plan: %s' % exc,
            file=sys.stderr,
        )
        return 1

    try:
        validate_plan_data(raw)
    except DecomposerError as exc:
        print('%s: %s' % (exc.code, exc.message), file=sys.stderr)
        return exc.exit_code

    print('VALID')
    return 0


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == 'plan':
        return _run_plan(args)
    if args.command == 'validate':
        return _run_validate(args)

    parser.error('unknown command')
    return 2
