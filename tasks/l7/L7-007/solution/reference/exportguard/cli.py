"""Command line interface for exportguard."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import exporter, profiles
from .config import ConfigError, load_config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="exportguard",
        description="Policy-aware SQLite export tool with manifests and audit records.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    listing = sub.add_parser("list-profiles", help="list available profile names")
    listing.add_argument("--profiles-dir", default=None, help="profiles directory (default: config profiles_dir)")

    exp = sub.add_parser("export", help="export a database table using a profile")
    exp.add_argument("--db", required=True, help="SQLite database path")
    exp.add_argument("--profile", required=True, help="profile name (slug)")
    exp.add_argument("--profiles-dir", default=None, help="profiles directory (default: config profiles_dir)")
    exp.add_argument("--out", required=True, help="output CSV or JSON path")
    exp.add_argument("--manifest", default=None, help="manifest path (default: <out>.manifest.json)")
    exp.add_argument("--audit", default=None, help="audit JSONL path (default: <out>.audit.jsonl)")
    exp.add_argument("--log-file", default=None, help="log file path (default: <out>.log)")
    exp.add_argument("--log-level", default=None, help="log level (default: config log_level)")
    exp.add_argument("--format", choices=["csv", "json"], default=None, help="output format")
    exp.add_argument("--profiles-dir-config", default=None, help=argparse.SUPPRESS)
    return parser


def _load_cli_config() -> dict:
    if Path("config/exportguard.json").is_file():
        return load_config("config/exportguard.json")
    return load_config(None)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = _load_cli_config()
        if args.command == "list-profiles":
            profiles_dir = args.profiles_dir or cfg["profiles_dir"]
            names = profiles.list_profiles(profiles_dir)
            print(json.dumps({"profiles": names}, ensure_ascii=False))
            return 0
        if args.command == "export":
            profiles_dir = args.profiles_dir or cfg["profiles_dir"]
            out_path = args.out
            manifest_path = args.manifest or (out_path + ".manifest.json")
            audit_path = args.audit if args.audit is not None else (out_path + ".audit.jsonl")
            log_file = args.log_file if args.log_file is not None else (out_path + ".log")
            log_level = args.log_level or cfg.get("log_level", "INFO")
            manifest = exporter.export(
                db_path=args.db,
                profile_name=args.profile,
                profiles_dir=profiles_dir,
                out_path=out_path,
                manifest_path=manifest_path,
                audit_path=audit_path,
                log_file=log_file,
                log_level=log_level,
                fmt=args.format,
                config=cfg,
            )
            print(json.dumps(manifest, ensure_ascii=False))
            return 0
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2
