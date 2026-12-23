"""Command line interface for ledger_import."""

from __future__ import annotations

import argparse
import json
import sys

from .importer import import_batch


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ledger_import")
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import")
    imp.add_argument("--source", required=True)
    imp.add_argument("--db", required=True)
    imp.add_argument("--report", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "import":
        report, ok = import_batch(args.source, args.db, args.report)
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        return 0 if ok else 2
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
