"""Command line interface for tidepool."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys

from . import __version__
from .aggregate import bucket_sql
from .check import run_check
from .db import connect
from .ingest import BatchConflictError, import_batch
from .migrate import migrate
from .queries import query_buckets, query_daily
from .retention import cleanup


def _cmd_migrate(args):
    print(json.dumps(migrate(args.db), sort_keys=True))
    return 0


def _cmd_ingest(args):
    try:
        summary = import_batch(args.db, args.input, args.batch_id)
    except BatchConflictError as exc:
        print(f"conflict: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True))
    return 0


def _cmd_query(args):
    conn = connect(args.db)
    try:
        if args.query_command == "buckets":
            result = query_buckets(conn, args.from_ts, args.to_ts)
        else:
            result = query_daily(conn, args.from_day, args.to_day)
    finally:
        conn.close()
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


def _cmd_cleanup(args):
    summary = cleanup(args.db, args.before)
    print(json.dumps(summary, sort_keys=True))
    return 0


def _cmd_check(args):
    result = run_check(args.db)
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("ok") else 1


def _cmd_rebuild(args):
    conn = connect(args.db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM aggregates")
            conn.execute(
                f"""
                INSERT INTO aggregates(bucket_start, metric, event_count, value_sum)
                SELECT {bucket_sql("ts_utc")}, metric, COUNT(*), SUM(value)
                FROM raw_events
                GROUP BY 1, 2
                """
            )
            rows = conn.execute("SELECT COUNT(*) AS n FROM aggregates").fetchone()["n"]
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    print(json.dumps({"aggregated_rows": int(rows)}, sort_keys=True))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="tidepool", description="Offline edge telemetry service")
    parser.add_argument("--version", action="version", version=f"tidepool {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_migrate = sub.add_parser("migrate", help="create or migrate the database")
    p_migrate.add_argument("--db", required=True)
    p_migrate.add_argument("--json", action="store_true")
    p_migrate.set_defaults(func=_cmd_migrate)

    p_init = sub.add_parser("init", help="alias for migrate")
    p_init.add_argument("--db", required=True)
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=_cmd_migrate)

    p_ingest = sub.add_parser("ingest", help="ingest a JSONL event batch")
    p_ingest.add_argument("--db", required=True)
    p_ingest.add_argument("--input", required=True)
    p_ingest.add_argument("--batch-id", required=True)
    p_ingest.add_argument("--json", action="store_true")
    p_ingest.set_defaults(func=_cmd_ingest)

    p_query = sub.add_parser("query", help="query aggregates")
    qsub = p_query.add_subparsers(dest="query_command", required=True)
    p_buckets = qsub.add_parser("buckets", help="query 5-minute buckets")
    p_buckets.add_argument("--db", required=True)
    p_buckets.add_argument("--from", dest="from_ts", required=True)
    p_buckets.add_argument("--to", dest="to_ts", required=True)
    p_buckets.add_argument("--json", action="store_true")
    p_buckets.set_defaults(func=_cmd_query)
    p_daily = qsub.add_parser("daily", help="query daily rollups")
    p_daily.add_argument("--db", required=True)
    p_daily.add_argument("--from", dest="from_day", required=True)
    p_daily.add_argument("--to", dest="to_day", required=True)
    p_daily.add_argument("--json", action="store_true")
    p_daily.set_defaults(func=_cmd_query)

    p_cleanup = sub.add_parser("cleanup", help="apply retention cleanup")
    p_cleanup.add_argument("--db", required=True)
    p_cleanup.add_argument("--before", required=True)
    p_cleanup.add_argument("--json", action="store_true")
    p_cleanup.set_defaults(func=_cmd_cleanup)

    p_check = sub.add_parser("check", help="check database consistency")
    p_check.add_argument("--db", required=True)
    p_check.add_argument("--json", action="store_true")
    p_check.set_defaults(func=_cmd_check)

    p_rebuild = sub.add_parser("rebuild", help="rebuild aggregates from raw events")
    p_rebuild.add_argument("--db", required=True)
    p_rebuild.add_argument("--json", action="store_true")
    p_rebuild.set_defaults(func=_cmd_rebuild)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, json.JSONDecodeError, OSError, sqlite3.DatabaseError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
