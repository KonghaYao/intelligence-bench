"""Command line interface for relayd."""

from __future__ import annotations

import argparse
import json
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
                    tenant = enqueue_job(conn, spec)
                    submitted.append(tenant["id"])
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
    finally:
        conn.close()
    ok = integrity == "ok"
    print(json.dumps({"ok": ok, "integrity": integrity, "counts": counts}, sort_keys=True))
    return 0 if ok else 1


def _cmd_run(args):
    conn = connect(args.db)
    try:
        init_db(conn)
    finally:
        conn.close()
    stop_event = threading.Event()
    if args.workers <= 1:
        # still goes through the shared worker implementation
        pass
    return run_until_empty(
        args.db,
        args.workers,
        args.log_dir,
        args.lease_seconds,
        args.retry_base,
        args.retry_max,
    )


def _cmd_worker(args):
    conn = connect(args.db)
    try:
        init_db(conn)
    finally:
        conn.close()
    stop_event = threading.Event()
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

    p_check = sub.add_parser("check", help="run SQLite integrity checks")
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
    except (ValueError, json.JSONDecodeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
