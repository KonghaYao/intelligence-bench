"""Command line interface for relayd (autonomy-hardened reference)."""

from __future__ import annotations

import argparse
import json
import signal
import sqlite3
import sys
import threading
from pathlib import Path

from . import __version__
from .store import (
    DEFAULT_LEASE_SECONDS,
    JobExistsError,
    connect,
    enqueue_job,
    get_job,
    init_db,
    status_counts,
)
from .worker import run_until_empty, worker_daemon


def _cmd_init(args):
    conn = connect(args.db)
    try:
        init_db(conn)
    finally:
        conn.close()
    print(json.dumps({"db": str(args.db), "status": "initialized"}))
    return 0


def _cmd_submit(args):
    conn = connect(args.db)
    try:
        init_db(conn)
        if args.batch:
            submitted = []
            with Path(args.batch).open(encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    spec = json.loads(line)
                    job = enqueue_job(conn, spec)
                    submitted.append(job["id"])
            print(json.dumps({"submitted": len(submitted), "ids": submitted}))
            return 0
        spec = json.loads(Path(args.job).read_text(encoding="utf-8"))
        try:
            job = enqueue_job(conn, spec)
        except JobExistsError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(job, ensure_ascii=False, sort_keys=True))
        return 0
    finally:
        conn.close()


def _cmd_show(args):
    conn = connect(args.db)
    try:
        init_db(conn)
        job = get_job(conn, args.id)
    finally:
        conn.close()
    if job is None:
        print(f"job not found: {args.id}", file=sys.stderr)
        return 1
    print(json.dumps(job, ensure_ascii=False, sort_keys=True))
    return 0


def _cmd_status(args):
    conn = connect(args.db)
    try:
        init_db(conn)
        counts = status_counts(conn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(counts, sort_keys=True))
    else:
        for key in ("queued", "running", "done", "failed", "dead_letter", "total"):
            print(f"{key}: {counts[key]}")
    return 0


def _cmd_check(args):
    conn = connect(args.db)
    try:
        init_db(conn)
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        counts = status_counts(conn)
        total_rows = conn.execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"]
        bad_dead = conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE dead_letter = 1 AND status != 'failed'"
        ).fetchone()["n"]
        missing_effects = conn.execute(
            """
            SELECT COUNT(*) AS n FROM jobs
            WHERE status = 'done' AND side_effect IS NOT NULL
              AND id NOT IN (SELECT job_id FROM effects)
            """
        ).fetchone()["n"]
    finally:
        conn.close()
    ok = (
        integrity == "ok"
        and int(total_rows) == counts["total"]
        and int(bad_dead) == 0
        and int(missing_effects) == 0
    )
    print(
        json.dumps(
            {
                "ok": ok,
                "integrity": integrity,
                "counts": counts,
                "rows": int(total_rows),
                "bad_dead_letter_rows": int(bad_dead),
                "missing_effects": int(missing_effects),
            },
            sort_keys=True,
        )
    )
    return 0 if ok else 1


def _install_signal_handlers(stop_event):
    def handler(signum, frame):  # noqa: ARG001
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def _cmd_run(args):
    conn = connect(args.db)
    try:
        init_db(conn)
    finally:
        conn.close()
    stop_event = threading.Event()
    _install_signal_handlers(stop_event)
    return run_until_empty(
        args.db,
        args.workers,
        args.log_dir,
        args.lease_seconds,
        args.retry_base,
        args.retry_max,
        stop_event=stop_event,
        drain_timeout=args.drain_timeout,
    )


def _cmd_worker(args):
    conn = connect(args.db)
    try:
        init_db(conn)
    finally:
        conn.close()
    stop_event = threading.Event()
    _install_signal_handlers(stop_event)
    return worker_daemon(
        args.db,
        args.workers,
        args.log_dir,
        args.lease_seconds,
        args.retry_base,
        args.retry_max,
        stop_event,
        drain_timeout=args.drain_timeout,
        poll_interval=args.poll_interval,
    )


def build_parser():
    parser = argparse.ArgumentParser(prog="relayd", description="Offline local batch job relay")
    parser.add_argument("--version", action="version", version=f"relayd {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="initialize the SQLite queue")
    p_init.add_argument("--db", required=True)
    p_init.set_defaults(func=_cmd_init)

    p_submit = sub.add_parser("submit", help="submit one job JSON file or a JSONL batch")
    p_submit.add_argument("--db", required=True)
    group = p_submit.add_mutually_exclusive_group(required=True)
    group.add_argument("--job", help="path to a job JSON file")
    group.add_argument("--batch", help="path to a JSONL file of job specs")
    p_submit.set_defaults(func=_cmd_submit)

    p_show = sub.add_parser("show", help="show one job as JSON")
    p_show.add_argument("--db", required=True)
    p_show.add_argument("--id", required=True)
    p_show.add_argument("--json", action="store_true")
    p_show.set_defaults(func=_cmd_show)

    p_status = sub.add_parser("status", help="show queue status counts")
    p_status.add_argument("--db", required=True)
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=_cmd_status)

    p_check = sub.add_parser("check", help="run SQLite and state consistency checks")
    p_check.add_argument("--db", required=True)
    p_check.set_defaults(func=_cmd_check)

    def add_worker_options(p):
        p.add_argument("--db", required=True)
        p.add_argument("--workers", type=int, default=4)
        p.add_argument("--lease-seconds", type=float, default=DEFAULT_LEASE_SECONDS)
        p.add_argument("--log-dir", default="logs")
        p.add_argument("--retry-base", type=float, default=0.2)
        p.add_argument("--retry-max", type=float, default=30.0)

    p_run = sub.add_parser("run", help="process jobs until the queue is terminal")
    add_worker_options(p_run)
    p_run.add_argument("--drain-timeout", type=float, default=8.0)
    p_run.set_defaults(func=_cmd_run)

    p_worker = sub.add_parser("worker", help="run the long-lived worker daemon")
    add_worker_options(p_worker)
    p_worker.add_argument("--drain-timeout", type=float, default=8.0)
    p_worker.add_argument("--poll-interval", type=float, default=0.05)
    p_worker.set_defaults(func=_cmd_worker)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, json.JSONDecodeError, OSError, sqlite3.DatabaseError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
