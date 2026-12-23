from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .core import (
    InvalidInput,
    build_integrated,
    compare_with_baseline,
    create_report,
    load_baseline,
    load_contracts,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m contract_accept")
    subparsers = parser.add_subparsers(dest="command", required=True)

    merge_parser = subparsers.add_parser("merge")
    merge_parser.add_argument("--contracts", required=True)
    merge_parser.add_argument("--out", required=True)
    merge_parser.add_argument("--report", required=True)
    merge_parser.add_argument("--baseline", required=False)
    return parser


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + chr(10)
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        contracts = load_contracts(Path(args.contracts))
        baseline = None
        if args.baseline is not None:
            baseline = load_baseline(Path(args.baseline))

        integrated, issues = build_integrated(contracts)
        if baseline is not None:
            compare_with_baseline(integrated, baseline, issues)

        report = create_report(integrated, issues, baseline is not None)
    except InvalidInput as exc:
        sys.stderr.write("INVALID_INPUT: " + str(exc) + chr(10))
        return 2

    if report["accepted"]:
        _write_json(Path(args.out), integrated)
        _write_json(Path(args.report), report)
        return 0

    _write_json(Path(args.report), report)
    return 1
