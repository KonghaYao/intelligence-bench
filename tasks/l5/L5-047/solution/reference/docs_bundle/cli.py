from __future__ import annotations

import argparse
import sys

from .core import InvalidInput, build_project


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="docs_bundle")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build", help="Build and validate documentation")
    build.add_argument("--src", required=True, help="Source directory containing modules/")
    build.add_argument("--out", required=True, help="Output site directory")
    build.add_argument("--report", required=True, help="Acceptance report path")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "build":
        try:
            return build_project(args.src, args.out, args.report)
        except InvalidInput as exc:
            print(f"INVALID_INPUT: {exc}", file=sys.stderr)
            return 2

    return 2
