"""Command line interface for logmill."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .ingest import IngestError, ingest
from .report import build_report
from .verify import verify_archive


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="logmill")
    sub = parser.add_subparsers(dest="command", required=True)

    ingest_p = sub.add_parser("ingest", help="archive JSONL input files")
    ingest_p.add_argument("--input", default="input")
    ingest_p.add_argument("--archive", default="archive")

    verify_p = sub.add_parser("verify", help="verify archive structure and records")
    verify_p.add_argument("--archive", default="archive")

    report_p = sub.add_parser("report", help="print archive summary as JSON")
    report_p.add_argument("--archive", default="archive")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "ingest":
        try:
            ingest(Path(args.input), Path(args.archive))
        except IngestError as exc:
            print(f"INGEST_ERROR: {exc}", file=sys.stderr)
            return 1
        except (ValueError, KeyError, OSError) as exc:
            print(f"INGEST_ERROR: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.command == "verify":
        errors = verify_archive(Path(args.archive))
        if errors:
            print("INVALID_ARCHIVE: " + "; ".join(errors), file=sys.stderr)
            return 1
        print("OK")
        return 0

    if args.command == "report":
        try:
            report = build_report(Path(args.archive))
        except OSError as exc:
            print(f"REPORT_ERROR: {exc}", file=sys.stderr)
            return 1
        import json

        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    parser.error(f"unknown command: {args.command}")
    return 2
