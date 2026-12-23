from __future__ import annotations

import argparse
import json
from pathlib import Path

from .models import load_jobs
from .planner import build_plan
from .replay import replay_history


def _dump(payload: dict, out) -> int:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)
    if out:
        Path(out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ciplan")
    sub = parser.add_subparsers(dest="command", required=True)
    plan_parser = sub.add_parser("plan", help="build an execution plan from jobs/")
    plan_parser.add_argument("--jobs", default="jobs")
    plan_parser.add_argument("--out", default=None)
    replay_parser = sub.add_parser("replay", help="replay recorded nightly history")
    replay_parser.add_argument("history", nargs="?", default="history")
    replay_parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)
    if args.command == "plan":
        doc = load_jobs(args.jobs)
        return _dump(build_plan(doc), args.out)
    result = replay_history(args.history)
    return _dump(result, args.out)
