"""Command-line interface for perfgate."""

from __future__ import annotations

import argparse
import json
import sys

from .gate import evaluate_cases
from .io_utils import load_cases, load_policy
from .report import render_text


def build_parser():
    parser = argparse.ArgumentParser(prog="perfgate", description="offline performance gate")
    sub = parser.add_subparsers(dest="command", required=True)
    gate = sub.add_parser("gate", help="evaluate benchmark results against policy")
    gate.add_argument("--results", required=True, help="JSONL file or directory of JSONL files")
    gate.add_argument("--policy", default="policy.json", help="policy.json path")
    gate.add_argument("--format", choices=("json", "text"), default="json", help="output format")
    return parser


def main(argv=None):
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    if args.command != "gate":
        parser.print_usage(sys.stderr)
        return 2
    try:
        policy = load_policy(args.policy)
        cases = load_cases(args.results)
        report = evaluate_cases(cases, policy)
    except (FileNotFoundError, ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"perfgate: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render_text(report))
    return 1 if report["summary"]["blocked"] > 0 else 0
