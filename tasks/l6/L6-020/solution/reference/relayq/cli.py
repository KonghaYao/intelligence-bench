import argparse
import json
import sys

from .audit import record_audit
from .diagnostics import doctor, list_state
from .lock import WorkerLockError
from .scheduler import FaultInjected, run_worker
from .storage import (
    DEFAULT_MAX_ATTEMPTS,
    connect_raw,
    json_dumps,
    migrate_database,
    now_ms,
    transaction,
)


def _print_json(obj, stream=None):
    if stream is None:
        stream = sys.stdout
    stream.write(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n")
    stream.flush()


def command_enqueue(args):
    try:
        job = json.loads(args.job)
    except ValueError as exc:
        raise ValueError("invalid --job JSON: " + str(exc))
    if not isinstance(job, dict):
        raise ValueError("job must be a JSON object")
    handler = job.get("handler")
    job_args = job.get("args")
    if not isinstance(handler, str) or not handler:
        raise ValueError("job.handler must be a non-empty string")
    if not isinstance(job_args, dict):
        raise ValueError("job.args must be a JSON object")
    if args.max_attempts < 1:
        raise ValueError("--max-attempts must be >= 1")

    migrate_database(args.db)
    conn = connect_raw(args.db, readonly=False)
    try:
        stamp = now_ms()
        with transaction(conn):
            cur = conn.execute(
                """
                INSERT INTO jobs(
                    handler, args_json, status, attempts, max_attempts,
                    next_run_at_ms, created_at_ms, updated_at_ms
                ) VALUES(?, ?, 'ready', 0, ?, 0, ?, ?)
                """,
                (
                    handler,
                    json_dumps(job_args),
                    args.max_attempts,
                    stamp,
                    stamp,
                ),
            )
            job_id = cur.lastrowid
            record_audit(
                conn,
                "job_enqueued",
                job_id,
                stamp,
                {"handler": handler, "max_attempts": args.max_attempts},
            )
        return {"ok": True, "id": job_id, "job_id": job_id, "status": "ready"}
    finally:
        conn.close()


def command_run(args):
    if args.lease_ms <= 0:
        raise ValueError("--lease-ms must be > 0")
    result = run_worker(
        args.db,
        args.sink,
        args.once,
        args.now,
        args.lease_ms,
    )
    return result


def command_list(args):
    return list_state(args.db)


def command_doctor(args):
    return doctor(args.db, sink_override=args.sink, repair=args.repair)


def command_migrate(args):
    before, after = migrate_database(args.db)
    return {"ok": True, "from_version": before, "to_version": after}


def build_parser():
    parser = argparse.ArgumentParser(prog="relayq")
    sub = parser.add_subparsers(dest="command", required=True)

    enqueue = sub.add_parser("enqueue")
    enqueue.add_argument("--db", required=True)
    enqueue.add_argument("--job", required=True)
    enqueue.add_argument(
        "--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS
    )
    enqueue.set_defaults(func=command_enqueue)

    run = sub.add_parser("run")
    run.add_argument("--db", required=True)
    run.add_argument("--once", action="store_true")
    run.add_argument("--sink", required=True)
    run.add_argument("--now", type=int, default=None)
    run.add_argument("--lease-ms", type=int, default=30000)
    run.set_defaults(func=command_run)

    list_cmd = sub.add_parser("list")
    list_cmd.add_argument("--db", required=True)
    list_cmd.add_argument("--json", action="store_true")
    list_cmd.set_defaults(func=command_list)

    doctor_cmd = sub.add_parser("doctor")
    doctor_cmd.add_argument("--db", required=True)
    doctor_cmd.add_argument("--repair", action="store_true")
    doctor_cmd.add_argument("--json", action="store_true")
    doctor_cmd.add_argument("--sink", default=None)
    doctor_cmd.set_defaults(func=command_doctor)

    migrate = sub.add_parser("migrate")
    migrate.add_argument("--db", required=True)
    migrate.set_defaults(func=command_migrate)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = args.func(args)
        _print_json(result)
        return 0
    except FaultInjected as exc:
        _print_json(
            {"ok": False, "fault": str(exc), "error": "injected fault"},
            sys.stderr,
        )
        return 70
    except WorkerLockError as exc:
        _print_json(
            {"ok": False, "error": str(exc), "kind": "worker_lock"},
            sys.stderr,
        )
        return 2
    except Exception as exc:
        _print_json(
            {"ok": False, "error": str(exc), "kind": type(exc).__name__},
            sys.stderr,
        )
        return 1
