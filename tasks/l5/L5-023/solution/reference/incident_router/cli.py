"""Command line interface for incident_router."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import assign_incidents


def _read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="incident_router.cli")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("--services", required=True)
    plan_parser.add_argument("--engineers", required=True)
    plan_parser.add_argument("--incidents", required=True)
    plan_parser.add_argument("--out")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        services = _read_json(args.services)
        engineers = _read_json(args.engineers)
        incidents = _read_json(args.incidents)

        result = assign_incidents(services, engineers, incidents)
        rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"

        if args.out:
            Path(args.out).write_text(rendered, encoding="utf-8")
        else:
            sys.stdout.write(rendered)
    except (ValueError, OSError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
