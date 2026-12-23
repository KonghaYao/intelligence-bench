from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from typing import Any, Dict, List

from . import run_recovery


def _build_cli_runner(responses: Any):
    positions: Dict[str, int] = defaultdict(int)

    if not isinstance(responses, dict):
        responses = {}

    def runner(stage: dict, attempt: int) -> dict:
        sid = str(stage.get("id"))
        configured = responses.get(sid)

        if isinstance(configured, list):
            index = positions[sid]
            positions[sid] += 1
            if index < len(configured):
                item = configured[index]
                if isinstance(item, dict):
                    return item
        elif isinstance(configured, dict):
            index = positions[sid]
            positions[sid] += 1
            if index == 0:
                return configured

        return {
            "status": "permanent",
            "error": f"no scripted response for stage {sid} attempt {attempt}",
        }

    return runner


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m ci_recovery",
        description="Run a minimal CI recovery plan from a JSON payload.",
    )
    parser.add_argument(
        "--input",
        "-i",
        help="Path to a JSON file. If omitted, JSON is read from standard input.",
    )
    args = parser.parse_args(argv)

    if args.input:
        with open(args.input, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    else:
        raw = sys.stdin.read()
        if not raw.strip():
            parser.print_help()
            return 0
        payload = json.loads(raw)

    if not isinstance(payload, dict):
        raise ValueError("input JSON must be an object")

    workflow = payload.get("workflow", {})
    previous_run = payload.get("previous_run", {})
    responses = payload.get("responses", {})

    report = run_recovery(workflow, previous_run, _build_cli_runner(responses))
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2, sort_keys=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
