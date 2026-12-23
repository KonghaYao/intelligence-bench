from __future__ import annotations

import argparse
import json
import sys

from .planner import plan_transcode


def _build_parser():
    parser = argparse.ArgumentParser(prog="python -m transcode_dispatch.cli")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("--nodes", required=True)
    plan_parser.add_argument("--storages", required=True)
    plan_parser.add_argument("--jobs", required=True)
    plan_parser.add_argument("--out")
    return parser


def _load_json(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command != "plan":
        return 2

    try:
        nodes = _load_json(args.nodes)
        storages = _load_json(args.storages)
        jobs = _load_json(args.jobs)
        result = plan_transcode(nodes, storages, jobs)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        if args.out:
            with open(args.out, "w", encoding="utf-8") as handle:
                json.dump(result, handle, ensure_ascii=False, indent=2)
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
