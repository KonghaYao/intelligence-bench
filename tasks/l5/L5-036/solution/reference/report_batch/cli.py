from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .core import ScenarioError, load_scenario, run_scenario


def _write_report(path: str, report: dict[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="report_batch")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="run a batch scenario")
    run_parser.add_argument("--scenario", required=True)
    run_parser.add_argument("--out", required=True)

    args = parser.parse_args(argv)

    try:
        scenario = load_scenario(args.scenario)
        report = run_scenario(scenario)
    except ScenarioError as exc:
        print(f"invalid scenario: {exc}", file=sys.stderr)
        return 2

    try:
        _write_report(args.out, report)
    except (OSError, TypeError, ValueError) as exc:
        print(f"failed to write report: {exc}", file=sys.stderr)
        return 1

    return 0
