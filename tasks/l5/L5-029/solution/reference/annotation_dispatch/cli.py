"""Command-line interface for annotation_dispatch."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from . import dispatch


def _read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m annotation_dispatch.cli")
    subparsers = parser.add_subparsers(dest="command", required=True)

    dispatch_parser = subparsers.add_parser(
        "dispatch", help="Dispatch annotation tasks and QA reviews"
    )
    dispatch_parser.add_argument("--annotators", required=True)
    dispatch_parser.add_argument("--qa-reviewers", required=True)
    dispatch_parser.add_argument("--tasks", required=True)
    dispatch_parser.add_argument("--policy", required=True)
    dispatch_parser.add_argument("--out", required=True)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command != "dispatch":
        parser.error("unsupported command")

    try:
        annotators = _read_json(args.annotators)
        qa_reviewers = _read_json(args.qa_reviewers)
        tasks = _read_json(args.tasks)
        policy = _read_json(args.policy)
        plan = dispatch(annotators, qa_reviewers, tasks, policy)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(plan, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
