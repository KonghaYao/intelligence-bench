from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from . import plan_release


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m release_orchestrator.cli",
        description="Plan a multi-repository release.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan", help="Create a release plan")
    plan_parser.add_argument("--repos", required=True, help="Path to repos JSON")
    plan_parser.add_argument("--runners", required=True, help="Path to runners JSON")
    plan_parser.add_argument("--release", required=True, help="Path to release JSON")
    plan_parser.add_argument(
        "--approvers", required=True, help="Path to approvers JSON"
    )
    plan_parser.add_argument("--out", help="Optional output JSON path")
    return parser


def _load_json(path: str) -> object:
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command != "plan":
        parser.error("unknown command")
        return 2

    try:
        repos = _load_json(args.repos)
        runners = _load_json(args.runners)
        release = _load_json(args.release)
        approvers = _load_json(args.approvers)
        result = plan_release(repos, runners, release, approvers)
        serialized = json.dumps(result, ensure_ascii=False, indent=2) + "\n"

        if args.out:
            Path(args.out).write_text(serialized, encoding="utf-8")
        else:
            sys.stdout.write(serialized)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
