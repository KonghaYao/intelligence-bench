"""Command line interface for notifyrelay with redacted errors."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import service, store
from .config import ConfigError, load_config
from .redact import collect_secrets, redact_text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="notifyrelay",
        description="Local notification delivery service with SQLite queue.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    ingest = sub.add_parser("ingest", help="ingest JSONL events from a spool path")
    ingest.add_argument("--spool", default=None, help="spool file or directory (default: config spool_dir)")
    ingest.add_argument("--db", default=None, help="SQLite queue path (default: config db_path)")
    ingest.add_argument("--config", default=None, help="JSON config path")
    ingest.add_argument("--config-default", action="store_true", help="use config/default.json when present")

    deliver = sub.add_parser("deliver", help="deliver pending queued events")
    deliver.add_argument("--db", default=None, help="SQLite queue path (default: config db_path)")
    deliver.add_argument("--config", default=None, help="JSON config path")
    deliver.add_argument("--limit", type=int, default=None, help="maximum queued events to scan")
    deliver.add_argument("--max-events", type=int, default=None, help="maximum events to process")
    deliver.add_argument("--once", action="store_true", help="run a single delivery pass (default)")

    status = sub.add_parser("status", help="print queue status summary as JSON")
    status.add_argument("--db", default=None, help="SQLite queue path (default: config db_path)")
    status.add_argument("--config", default=None, help="JSON config path")

    return parser


def _resolve_config(args) -> dict:
    config_path = getattr(args, "config", None)
    if not config_path and Path("config/default.json").is_file():
        config_path = "config/default.json"
    cfg = load_config(config_path)
    if getattr(args, "db", None):
        cfg["db_path"] = args.db
    return cfg


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = None
    try:
        cfg = _resolve_config(args)
        if args.command == "ingest":
            count = service.ingest(cfg, args.spool)
            print(json.dumps({"accepted": count}, ensure_ascii=False))
            return 0
        if args.command == "deliver":
            result = service.deliver(
                cfg,
                limit=args.limit,
                max_events=args.max_events,
            )
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == "status":
            conn = store.connect(cfg["db_path"])
            try:
                summary = store.status_summary(conn)
            finally:
                conn.close()
            print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
            return 0
    except ConfigError as exc:
        secrets = collect_secrets(cfg) if cfg else []
        print(f"error: {redact_text(exc, secrets)}", file=sys.stderr)
        return 2
    except Exception as exc:
        secrets = collect_secrets(cfg) if cfg else []
        print(f"error: {redact_text(exc, secrets)}", file=sys.stderr)
        return 2
    return 2
