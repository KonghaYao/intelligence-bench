import argparse
import sys

from .core import (
    SplitError,
    advance_roadmap,
    atomic_write_json,
    build_roadmap,
    load_json_file,
    load_policy,
    load_snapshot,
    validate_roadmap,
)


def _plan(args):
    try:
        snapshot = load_snapshot(args.snapshot)
        policy = load_policy(args.policy)
        roadmap = build_roadmap(snapshot, policy)
        atomic_write_json(args.out, roadmap)
        return 0
    except SplitError as exc:
        print(exc.text(), file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


def _validate(args):
    try:
        snapshot = load_snapshot(args.snapshot)
        policy = load_policy(args.policy)
        roadmap = load_json_file(args.roadmap, "INVALID_ROADMAP")
        validate_roadmap(roadmap, snapshot, policy)
    except SplitError as exc:
        detail = exc.message if exc.code == "INVALID_ROADMAP" else exc.text()
        print(f"INVALID_ROADMAP: {detail}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"INVALID_ROADMAP: {exc}", file=sys.stderr)
        return 1
    print("VALID")
    return 0


def _advance(args):
    try:
        snapshot = load_snapshot(args.snapshot)
        policy = load_policy(args.policy)
        roadmap = load_json_file(args.roadmap, "GATE_FAILED")
        validate_roadmap(roadmap, snapshot, policy)
        advance_roadmap(
            roadmap=roadmap,
            snapshot=snapshot,
            policy=policy,
            state_path=args.state,
            out_path=args.out,
            requested_release=args.release,
        )
        return 0
    except SplitError as exc:
        detail = exc.message if exc.code == "GATE_FAILED" else exc.text()
        print(f"GATE_FAILED: {detail}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"GATE_FAILED: {exc}", file=sys.stderr)
        return 1


def _build_parser():
    parser = argparse.ArgumentParser(prog="splitplan")
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan")
    p_plan.add_argument("--snapshot", required=True)
    p_plan.add_argument("--policy", required=True)
    p_plan.add_argument("--out", required=True)
    p_plan.set_defaults(func=_plan)

    p_validate = sub.add_parser("validate")
    p_validate.add_argument("--roadmap", required=True)
    p_validate.add_argument("--snapshot", required=True)
    p_validate.add_argument("--policy", required=True)
    p_validate.set_defaults(func=_validate)

    p_advance = sub.add_parser("advance")
    p_advance.add_argument("--roadmap", required=True)
    p_advance.add_argument("--snapshot", required=True)
    p_advance.add_argument("--policy", required=True)
    p_advance.add_argument("--state", required=True)
    p_advance.add_argument("--out", required=True)
    # Optional explicit release for idempotent inspection/retry. Without it the
    # next unfinished release is selected, as required by the default CLI.
    p_advance.add_argument("--release", dest="release", default=None)
    p_advance.set_defaults(func=_advance)

    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
