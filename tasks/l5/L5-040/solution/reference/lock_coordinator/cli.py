from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

from .engine import ValidationError, run_scenario


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lock_coordinator",
        description="Deterministic lock-conflict and deadlock simulator",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="run a scenario")
    run_parser.add_argument("--scenario", required=True, help="scenario JSON path")
    run_parser.add_argument("--out", required=True, help="report JSON path")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command != "run":
        return 2

    try:
        with open(args.scenario, "r", encoding="utf-8") as handle:
            scenario = json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"error: cannot read scenario: {exc}\n")
        return 2

    try:
        report = run_scenario(scenario)
    except ValidationError as exc:
        sys.stderr.write(f"error: invalid scenario: {exc}\n")
        return 2

    try:
        output_path = Path(args.out)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except OSError as exc:
        sys.stderr.write(f"error: cannot write report: {exc}\n")
        return 1

    return 0
