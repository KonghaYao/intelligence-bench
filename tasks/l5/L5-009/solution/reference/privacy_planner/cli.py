from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

from .planner import PlanError, build_plan


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="privacy_planner")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("--request", required=True)
    plan_parser.add_argument("--out", required=True)
    return parser


def _read_request(path_text: str):
    try:
        text = Path(path_text).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise PlanError("INVALID_REQUEST", "cannot read request JSON: " + str(exc)) from None

    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise PlanError("INVALID_REQUEST", "malformed request JSON: " + str(exc)) from None


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command != "plan":
        print("INVALID_REQUEST: unsupported command", file=sys.stderr)
        return 2

    try:
        request_data = _read_request(args.request)
        plan = build_plan(request_data)
        serialized = json.dumps(plan, ensure_ascii=False, indent=2) + chr(10)
        payload = serialized.encode("utf-8")
    except PlanError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    out_path = Path(args.out)
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(payload)
    except OSError as exc:
        print("OUTPUT_ERROR: cannot write plan: " + str(exc), file=sys.stderr)
        return 2

    return 0
